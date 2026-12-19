"""Monotonic anti-downgrade quality gate against the local STRM media library."""

from collections import deque
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import time

from . import subtitle_scope
from .domain import check_stop, child_path
from .media import work_identity
from .ownership import SUBTITLES

DEFAULT_STRM_ROOTS = ("/vol2/1000/strm/115/media",)
_MAX_EPISODE_SPAN = 200
_RECENT_HANDOFF_WINDOW_SECONDS = 7200
_RECENT_DUPLICATE_SYNC_WINDOW_SECONDS = 600
_EQUAL_TIER_TIMESTAMP_TOLERANCE = 5.0
_DUP_SEP_RE = re.compile(r"[.\s_\-]+")
_WORK_TMDB_MARKER_RE = re.compile(r"\{tmdb(?:id)?[-=]([1-9][0-9]*)\}", re.IGNORECASE)
_FFPROBE_TIMEOUT_SECONDS = 10.0
_PROBED_DURATION_CACHE_MAX = 256
_TV_REF_MIN_SECONDS = 720.0
_TV_TRUNCATED_RATIO = 0.45
_TV_TRUNCATED_CAP_SECONDS = 480.0
_TV_NEW_HQ_MIN_SECONDS = 240.0
_MOVIE_MIN_SECONDS = 300.0
_MOVIE_UNKNOWN_REF_MIN_SECONDS = 120.0
_MOVIE_SHORT_REF_SECONDS = 600.0
_NON_PROBEABLE_SUFFIXES = {".strm", ".iso"}
_HIGH_BITRATE_HINT_RE = re.compile(r"(?<![A-Za-z0-9])(?:HQ|EDR)(?![A-Za-z0-9])", re.IGNORECASE)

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
    "国产剧", "欧美剧", "日韩剧", "日剧", "韩剧", "港台剧", "日漫", "国漫", "日番", "欧美漫", "动画剧集",
    "综艺", "国产综艺", "外语综艺",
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
WEB_SOURCE_RE = re.compile(r"(?<![A-Za-z0-9])WEB[\s._/\-]*(?:DL|RIP)(?![A-Za-z0-9])", re.IGNORECASE)
KNOWN_SOURCE_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:WEB[\s._/\-]*(?:DL|RIP)|HDTV|BLU-?RAY|BDRIP|BRRIP|REMUX|BDMV|BD[\s._\-]*ISO|UHD[\s._\-]*ISO|BD(?:25|50|66|100)|ISO|DVD(?:RIP)?|HDRIP|CAM|TS|TC|SCR|MINIBD|(?:original|full)[\s._\-]+disc)(?![A-Za-z0-9])|原[盘盤])",
    re.IGNORECASE,
)
HD_RES_RE = re.compile(r"(?<![A-Za-z0-9])(?:2160p|1080[pi]|4k|uhd)(?![A-Za-z0-9])", re.IGNORECASE)


def _strip_media_extensions(filename: str) -> str:
    stem = Path(str(filename or "")).name
    if stem.lower().endswith(".strm"):
        stem = stem[:-5]
    lowered = stem.lower()
    for suffix in _VIDEO_SUFFIXES:
        if suffix != ".strm" and lowered.endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    return stem


def _normalize_duplicate_stem(filename: str) -> str:
    """Normalize punctuation/space differences (e.g. DDP.5.1 vs DDP 5.1) without rewriting codec tags."""
    stem = _strip_media_extensions(filename)
    return _DUP_SEP_RE.sub(".", stem).strip(".").casefold()


def _work_handoff_parts(relative: str, inbox: str) -> tuple[str, str]:
    """Return (work_destination, unit_relative) matching workhandoff.plan() for Symedia src dedup."""
    parts = PurePosixPath(str(relative or "").replace("\\", "/")).parts
    matches = [i for i, part in enumerate(parts[:-1]) if _WORK_TMDB_MARKER_RE.search(part)]
    if len(matches) != 1:
        return "", ""
    idx = matches[0]
    work_name = parts[idx]
    unit_rel = "/".join(parts[idx + 1:])
    if not (inbox and work_name and unit_rel):
        return "", ""
    try:
        return child_path(inbox, work_name), unit_rel
    except Exception:
        return "", ""


def _candidate_local_size(candidate: dict, existing_entry: dict | None) -> int | None:
    for raw in (
        candidate.get("size"),
        (existing_entry or {}).get("size"),
        (candidate.get("accepted_signature") or (None,))[0],
        (candidate.get("inventory_signature") or (None,))[0],
    ):
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
    local = candidate.get("local")
    if not local:
        return None
    try:
        st = Path(local).stat()
    except OSError:
        return None
    return int(st.st_size) if stat.S_ISREG(st.st_mode) and st.st_size > 0 else None


def normalize_media_stem_for_rules(filename: str) -> str:
    """Normalize .strm/video filenames so MP V3 rules score library & incoming media identically."""
    stem = _strip_media_extensions(filename)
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


def _inspect_strm_target(strm_path: Path) -> tuple[bool, int | None]:
    """Return (alive, verified_positive_byte_size_or_None) for a .strm target.

    Uses target_path.is_file() for liveness compatibility and stat() for positive size.
    Anti-downgrade fails closed (alive=True) on transient FUSE/mount errors or unmounted
    empty mountpoint directories; duplicate-skip fails open (size=None) unless stat()
    positively confirms a regular file with positive byte size.
    """
    try:
        text = strm_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False, None
    target = ""
    for line in text.splitlines():
        line = line.strip()
        if line:
            target = line
            break
    if not target:
        return False, None
    norm = target.replace("\\", "/")
    if "://" in norm:
        return True, None
    target_path = Path(target)
    if "/media/" in norm:
        mount_media_root = Path(norm.rsplit("/media/", 1)[0] + "/media")
        try:
            if not mount_media_root.is_dir():
                return True, None
            with os.scandir(mount_media_root) as it:
                if next(it, None) is None:
                    return True, None
            if not target_path.is_file():
                return False, None
            st = target_path.stat()
            return True, (int(st.st_size) if stat.S_ISREG(st.st_mode) and st.st_size > 0 else None)
        except OSError:
            return True, None
    try:
        if target_path.is_file():
            st = target_path.stat()
            if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                return True, int(st.st_size)
    except OSError:
        pass
    return True, None


def strm_target_alive(strm_path: Path) -> bool:
    """Verify the .strm target exists when its CloudNAS/media mount root is mounted locally.

    Conservatively returns True on transient FUSE/mount errors or an unmounted empty
    mountpoint directory so CD2 hiccups never allow downgrade overwrites.
    """
    return _inspect_strm_target(strm_path)[0]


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


def probe_video_duration(path: Path) -> float | None:
    """Probe physical media duration in seconds via ffprobe; fails open (None) on unavailable/unreadable inputs."""
    target = Path(path)
    if target.suffix.casefold() in _NON_PROBEABLE_SUFFIXES:
        return None
    try:
        if not target.is_file():
            return None
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(target),
            ],
            capture_output=True,
            text=True,
            timeout=_FFPROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        token = line.strip()
        if not token or token.upper() == "N/A":
            continue
        try:
            dur = float(token)
        except ValueError:
            continue
        if math.isfinite(dur) and dur > 0.0:
            return dur
    return None


def _cached_probe_duration(job: dict | None, local: str, prober) -> float | None:
    """Probe local video duration once per immutable (size, mtime_ns, ino) file signature."""
    if not callable(prober):
        return None
    target = Path(local)
    sig = None
    try:
        st = target.stat()
        sig = [st.st_size, st.st_mtime_ns, st.st_ino]
    except OSError:
        return None

    cache = job.get("probed_durations") if isinstance(job, dict) else None
    if isinstance(cache, dict):
        hit = cache.get(local)
        if isinstance(hit, dict) and hit.get("sig") == sig:
            sec = hit.get("seconds")
            if isinstance(sec, (int, float)) and not isinstance(sec, bool) and math.isfinite(sec) and sec > 0.0:
                return float(sec)

    dur_s = prober(target)
    if not isinstance(dur_s, (int, float)) or isinstance(dur_s, bool) or not math.isfinite(dur_s) or dur_s <= 0.0:
        return None

    if isinstance(job, dict):
        cache = job.setdefault("probed_durations", {})
        if len(cache) >= _PROBED_DURATION_CACHE_MAX and local not in cache:
            oldest = next(iter(cache))
            cache.pop(oldest, None)
        cache[local] = {"sig": sig, "seconds": round(float(dur_s), 2)}
    return float(dur_s)


def _evaluate_truncated_duration(
    local: str,
    name_candidates: list[str],
    mtype: str,
    unit_keys: tuple[tuple[int | None, int], ...],
    media_source: str,
    media_id: str,
    duration_ref_cache: dict,
    prober,
    ref_lookup=None,
    *,
    job: dict | None = None,
) -> dict | None:
    """Reject abnormally short/truncated trial rips before upload or Symedia handoff.

    Normal-length videos (>= 8 min TV / >= 5 min movie) short-circuit immediately
    after cached ffprobe with zero TMDB/Emby lookups and zero STRM directory scans.
    Only suspiciously short clips resolve reference duration via TMDB -> Emby fallback.
    """
    if not callable(prober):
        return None
    if mtype == "电视剧" and any(s == 0 for s, _ in unit_keys):
        return None
    dur_s = _cached_probe_duration(job, local, prober)
    if dur_s is None:
        return None

    if mtype == "电影" and dur_s >= _MOVIE_MIN_SECONDS:
        return None
    if mtype == "电视剧" and dur_s >= _TV_TRUNCATED_CAP_SECONDS:
        return None

    season = unit_keys[0][0] if mtype == "电视剧" and unit_keys else None
    cache_key = (_canonical_source(media_source), str(media_id or ""), mtype, season)
    if cache_key not in duration_ref_cache:
        ref_val = None
        if callable(ref_lookup) and media_source and media_id:
            try:
                looked = ref_lookup(_canonical_source(media_source), str(media_id), mtype, season)
                if isinstance(looked, (int, float)) and not isinstance(looked, bool) and math.isfinite(looked) and looked > 30.0:
                    ref_val = float(looked)
            except Exception:
                pass
        duration_ref_cache[cache_key] = ref_val
    ref_s = duration_ref_cache[cache_key]

    if mtype == "电影":
        if ref_s is not None:
            if ref_s < _MOVIE_SHORT_REF_SECONDS:
                return None
            if dur_s < _MOVIE_MIN_SECONDS:
                return {
                    "duration_seconds": round(float(dur_s), 1),
                    "reference_seconds": round(float(ref_s), 1),
                    "threshold_seconds": _MOVIE_MIN_SECONDS,
                }
            return None
        # Without confirmed movie runtime, only reject trailer-length clips (< 2 min) to avoid false positives on short films.
        if dur_s < _MOVIE_UNKNOWN_REF_MIN_SECONDS:
            return {
                "duration_seconds": round(float(dur_s), 1),
                "reference_seconds": None,
                "threshold_seconds": _MOVIE_UNKNOWN_REF_MIN_SECONDS,
            }
        return None

    if mtype == "电视剧":
        if ref_s is not None:
            if ref_s < _TV_REF_MIN_SECONDS:
                return None
            threshold = min(ref_s * _TV_TRUNCATED_RATIO, _TV_TRUNCATED_CAP_SECONDS)
            if dur_s < threshold:
                return {
                    "duration_seconds": round(float(dur_s), 1),
                    "reference_seconds": round(float(ref_s), 1),
                    "threshold_seconds": round(float(threshold), 1),
                }
            return None
        is_4k_hq = any(UHD_4K_RE.search(name) and _HIGH_BITRATE_HINT_RE.search(name) for name in name_candidates)
        if is_4k_hq and dur_s < _TV_NEW_HQ_MIN_SECONDS:
            return {
                "duration_seconds": round(float(dur_s), 1),
                "reference_seconds": None,
                "threshold_seconds": _TV_NEW_HQ_MIN_SECONDS,
            }
    return None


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


def _collect_work_dir_inventory(
    work_dir: Path,
    mtype: str,
    scorer,
    default_ctx: dict,
    roots=(),
) -> tuple[dict[tuple[int | None, int], list[tuple[int, float, str]]], dict[tuple[int | None, int], list[dict]]]:
    """Single rglob pass returning (score_baselines, exact_file_entries_by_unit)."""
    cat = _category_from_work_dir(work_dir, roots=roots)
    ctx = {**default_ctx}
    if not ctx.get("category") and cat:
        ctx["category"] = cat
    if mtype:
        ctx["type"] = mtype
    units = {}
    exact_units = {}
    try:
        strms = sorted(work_dir.rglob("*.strm"))
    except OSError:
        return units, exact_units
    for strm in strms:
        try:
            rel_parts = strm.relative_to(work_dir).parts[:-1]
        except ValueError:
            continue
        if _is_ignored_path(rel_parts, strm.stem):
            continue
        alive, target_size = _inspect_strm_target(strm)
        if not alive:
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
        if target_size is not None and target_size > 0:
            exact_rec = {
                "name": strm.name,
                "dup_stem": _normalize_duplicate_stem(strm.name),
                "size": target_size,
                "mtime": mtime,
            }
            for uk in unit_keys:
                exact_units.setdefault(uk, []).append(exact_rec)
        if callable(scorer):
            score = scorer(strm.name, ctx)
            if isinstance(score, int) and score > 0:
                record = (score, mtime, strm.name)
                for uk in unit_keys:
                    units.setdefault(uk, []).append(record)
    return units, exact_units


def _collect_work_dir_baselines(work_dir: Path, mtype: str, scorer, default_ctx: dict, roots=()) -> dict[tuple[int | None, int], list[tuple[int, float, str]]]:
    """Return unit -> list of (score, mtime, strm_name) for alive .strm files in work_dir."""
    units, _ = _collect_work_dir_inventory(work_dir, mtype, scorer, default_ctx, roots=roots)
    return units


def _merge_baseline_context(default_ctx: dict, other_media: dict, item_meta: dict, mtype: str) -> dict:
    """Merge sibling handoff context while keeping current classification pairs atomic and authoritative."""
    ctx = {**(other_media or {}), **(item_meta or {})}
    def_ctx = default_ctx or {}
    for key in ("media_source", "media_id", "origin_country", "original_language"):
        val = def_ctx.get(key)
        if val is not None and (not isinstance(val, str) or val.strip()):
            ctx[key] = val
    def_cat = str(def_ctx.get("category") or "").strip()
    def_cid = str(def_ctx.get("media_category_id") or "").strip()
    oth_cat = str(ctx.get("category") or "").strip()
    if def_cat or def_cid:
        # Keep specific split category from sibling only if incoming default_ctx merely fell back to unsplit "综艺".
        if not (def_cat == "综艺" and not def_cid and oth_cat in ("国产综艺", "外语综艺")):
            if def_cat:
                ctx["category"] = def_cat
            else:
                ctx.pop("category", None)
            if def_cid:
                ctx["media_category_id"] = def_cid
            else:
                ctx.pop("media_category_id", None)
    ctx["type"] = mtype
    return ctx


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
            ctx = _merge_baseline_context(default_ctx, other_media, item_meta, mtype)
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


def evaluate_candidates(job, candidates, config, host, store, *, defer_locals=(), stop=None) -> dict:
    """Evaluate incoming video candidates for truncated-clip integrity and monotonic STRM quality."""
    if not candidates:
        return {"mode": "allow", "details": [], "excluded_locals": set(), "excluded_entries": [], "message": "", "partial_message": ""}
    scorer = getattr(host, "score_media_candidate", None)
    prober = getattr(host, "probe_video_duration", None)
    if not callable(prober):
        prober = probe_video_duration
    ref_lookup = getattr(host, "lookup_reference_duration", None)
    roots = _configured_strm_roots(config, host)
    tupei = is_tupei_route(config, job)
    recent_available = callable(getattr(store, "recent_handed_off", None))
    can_score = callable(scorer) and bool(roots or recent_available)

    origin_fn = getattr(host, "download_origin_timestamp", None)
    origin_ts = float(origin_fn(job)) if callable(origin_fn) else float(job.get("created") or time.time())
    existing_by_local = {e["local"]: e for e in job.get("files", []) if e.get("local")}
    job_media = job.get("media") or {}
    transfer_cache = {}
    work_dir_cache = {}
    dir_cache = {}
    recent_cache = {}
    duration_ref_cache = {}

    def _get_work_dirs(media_source: str, media_id: str, mtype: str) -> list[Path]:
        if not (roots and media_source and media_id):
            return []
        wkey = (_canonical_source(media_source), str(media_id), mtype)
        if wkey not in work_dir_cache:
            work_dir_cache[wkey] = locate_scoped_work_dirs(roots, media_source, media_id, tupei=tupei, mtype=mtype)
        return work_dir_cache[wkey]

    def _collect_baselines_and_exact(media_source: str, media_id: str, mtype: str, merged_media: dict) -> tuple[dict, dict]:
        work_dirs = _get_work_dirs(media_source, media_id, mtype)
        if not merged_media.get("category") and not merged_media.get("media_category_id"):
            for work_dir in work_dirs:
                work_cat = _category_from_work_dir(work_dir, roots=roots)
                if work_cat:
                    merged_media["category"] = work_cat
                    break
        baseline_map = {}
        exact_map = {}
        for work_dir in work_dirs:
            cache_key = (work_dir, mtype, merged_media.get("category") or "", merged_media.get("media_category_id") or "")
            if cache_key not in dir_cache:
                dir_cache[cache_key] = _collect_work_dir_inventory(work_dir, mtype, scorer if can_score else None, merged_media, roots=roots)
            dir_scores, dir_exact = dir_cache[cache_key]
            for uk, rows in dir_scores.items():
                baseline_map.setdefault(uk, []).extend(rows)
            for uk, rows in dir_exact.items():
                exact_map.setdefault(uk, []).extend(rows)
        if can_score:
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
        return baseline_map, exact_map

    def _collect_baselines(media_source: str, media_id: str, mtype: str, merged_media: dict) -> dict:
        return _collect_baselines_and_exact(media_source, media_id, mtype, merged_media)[0]

    job_routing = (job or {}).get("routing") or {}
    cfg_routing = {}
    if hasattr(config, "routing"):
        try:
            cfg_routing = config.routing() or {}
        except Exception:
            cfg_routing = {}
    routing_inbox = str(job_routing.get("inbox") or cfg_routing.get("inbox") or getattr(config, "inbox", "") or "")
    routing_cd2_prefix = str(job_routing.get("cd2_prefix") or cfg_routing.get("cd2_prefix") or "")
    cleanup_inbox_enabled = bool(getattr(config, "cleanup_inbox", False))
    find_dup_fn = getattr(store, "find_handed_off_duplicate", None)

    def _match_identical_library_duplicate(
        *,
        candidate: dict,
        existing_entry: dict | None,
        relative: str,
        unit_keys: tuple[tuple[int | None, int], ...],
        exact_map: dict,
        incoming_score: int | None,
        baseline_map: dict,
    ) -> dict | None:
        """Detect byte-identical re-deliveries of files already alive in the media library (or mid-sync in Symedia)."""
        cand_size = _candidate_local_size(candidate, existing_entry)
        if not cand_size or cand_size <= 0:
            return None
        strictly_higher_upgrade = False
        if incoming_score is not None:
            for uk in unit_keys:
                if baseline_map.get(uk):
                    best_score = max(item[0] for item in baseline_map[uk])
                    if incoming_score > best_score:
                        strictly_higher_upgrade = True
                        break

        local_name = Path(candidate["local"]).name
        incoming_dup_stem = _normalize_duplicate_stem(local_name)
        incoming_sha1 = str(candidate.get("sha1") or (existing_entry or {}).get("sha1") or "").strip().casefold()

        # Proof 1: Every unit has an alive library .strm whose CloudNAS target stat() matches
        # exact byte size AND normalized release stem (tolerates Symedia DDP.5.1 -> DDP 5.1 spacing).
        if not strictly_higher_upgrade and incoming_dup_stem and all(
            any(rec["size"] == cand_size and rec["dup_stem"] == incoming_dup_stem for rec in exact_map.get(uk, ()))
            for uk in unit_keys
        ):
            first_match = next(
                rec for rec in exact_map[unit_keys[0]]
                if rec["size"] == cand_size and rec["dup_stem"] == incoming_dup_stem
            )
            return {
                "size": cand_size,
                "library_file": first_match["name"],
                "library_ts": first_match["mtime"],
                "match_basis": "live_strm_stem_and_size",
            }

        # Proof 2 & 3: Query handed_off history by exact Symedia inbox subpath + byte size (+ sha1 if present).
        # Note: Proof 2 intentionally bypasses `strictly_higher_upgrade` because Symedia destination renames may
        # strip quality tokens (e.g. DV), making the archived .strm score artificially lower than the identical
        # incoming file we already handed off; re-delivering the same inbox subpath would deadlock Symedia anyway.
        if not callable(find_dup_fn):
            return None
        work_dest, unit_rel = _work_handoff_parts(relative, routing_inbox)
        if not ((work_dest and unit_rel) or (routing_inbox and relative)):
            return None
        all_units_same_size_alive = all(
            any(rec["size"] == cand_size for rec in exact_map.get(uk, ()))
            for uk in unit_keys
        )
        now = time.time()
        # Fast path for brand-new episodes (99% of checks): Proof 2 cannot match when library has no
        # matching-size target, so bound the SQLite lookup to Proof 3's short sync/inbox window (< 2 ms).
        max_proof3_window = _RECENT_HANDOFF_WINDOW_SECONDS if cleanup_inbox_enabled else _RECENT_DUPLICATE_SYNC_WINDOW_SECONDS
        query_since = None if all_units_same_size_alive else (now - max_proof3_window)
        prior = None
        try:
            prior = find_dup_fn(
                job,
                routing_inbox=routing_inbox,
                relative=relative,
                size=cand_size,
                sha1=incoming_sha1,
                work_destination=work_dest,
                unit_relative=unit_rel,
                cd2_prefix=routing_cd2_prefix,
                since_ts=query_since,
            )
        except Exception:
            prior = None
        if not isinstance(prior, dict):
            return None
        if all_units_same_size_alive:
            first_match = next(rec for rec in exact_map[unit_keys[0]] if rec["size"] == cand_size)
            return {
                "size": cand_size,
                "library_file": first_match["name"],
                "library_ts": first_match["mtime"],
                "prior_batch": prior.get("batch", ""),
                "match_basis": "handed_off_path_and_live_size",
            }
        prior_ts = float(prior.get("handed_off_at") or 0)
        if prior_ts <= 0:
            return None
        age = now - prior_ts
        in_sync_lag = age <= _RECENT_DUPLICATE_SYNC_WINDOW_SECONDS
        in_unconsumed_work_inbox = (
            cleanup_inbox_enabled
            and prior.get("layout") == "work"
            and not prior.get("cleanup_done")
            and not prior.get("released")
            and age <= _RECENT_HANDOFF_WINDOW_SECONDS
        )
        if in_sync_lag or in_unconsumed_work_inbox:
            return {
                "size": cand_size,
                "library_file": Path(str(prior.get("relative") or local_name)).name,
                "library_ts": prior_ts,
                "prior_batch": prior.get("batch", ""),
                "match_basis": "recent_handed_off_exact_path",
            }
        return None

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
        if stop is not None:
            check_stop(stop)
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
        if media_source and media_id:
            merged_media.setdefault("media_source", _canonical_source(media_source))
            merged_media.setdefault("media_id", str(media_id))
        if not merged_media.get("category"):
            rel_cat = _category_from_parts(PurePosixPath(relative.replace("\\", "/")).parts)
            if rel_cat:
                merged_media["category"] = rel_cat
        merged_media["type"] = mtype

        trunc = _evaluate_truncated_duration(
            local, name_candidates, mtype, unit_keys,
            media_source, media_id, duration_ref_cache, prober, ref_lookup,
            job=job,
        )
        if trunc is not None:
            baseline_prios = {}
            if can_score and media_source and media_id:
                bmap = _collect_baselines(media_source, media_id, mtype, merged_media)
                for uk in unit_keys:
                    if bmap.get(uk):
                        best_s = max(row[0] for row in bmap[uk])
                        if best_s > 0:
                            baseline_prios[str(uk[1])] = int(best_s)
            detail = {
                "local": local,
                "relative": relative,
                "media_source": _canonical_source(media_source) if media_source else "",
                "media_id": str(media_id) if media_id else "",
                "type": mtype,
                "reason": "truncated_duration",
                "duration_seconds": trunc["duration_seconds"],
                "reference_seconds": trunc["reference_seconds"],
                "threshold_seconds": trunc["threshold_seconds"],
                "units": [[s, e] for s, e in unit_keys],
                "baseline_priorities": baseline_prios,
            }
            details.append(detail)
            superseded_videos.append((candidate, detail))
            continue

        if not (media_source and media_id):
            kept_videos.append(candidate)
            continue

        baseline_map, exact_map = _collect_baselines_and_exact(media_source, media_id, mtype, merged_media)
        incoming_score = None
        if can_score and any(baseline_map.get(uk) for uk in unit_keys):
            scores = [s for s in (scorer(name, merged_media) for name in name_candidates) if isinstance(s, int) and s > 0]
            if scores:
                incoming_score = max(scores)

        if can_score and incoming_score is not None and all(uk in baseline_map and baseline_map[uk] for uk in unit_keys):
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

            if all_superseded and unit_decisions:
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
                continue

        dup_match = _match_identical_library_duplicate(
            candidate=candidate,
            existing_entry=existing_by_local.get(local),
            relative=relative,
            unit_keys=unit_keys,
            exact_map=exact_map,
            incoming_score=incoming_score,
            baseline_map=baseline_map,
        )
        if dup_match is not None:
            detail = {
                "local": local,
                "relative": relative,
                "media_source": _canonical_source(media_source),
                "media_id": str(media_id),
                "type": mtype,
                "size": dup_match["size"],
                "library_file": dup_match["library_file"],
                "library_ts": dup_match["library_ts"],
                "match_basis": dup_match["match_basis"],
                "reason": "identical_library_duplicate",
            }
            if dup_match.get("prior_batch"):
                detail["prior_batch"] = dup_match["prior_batch"]
            details.append(detail)
            superseded_videos.append((candidate, detail))
            continue

        kept_videos.append(candidate)

    if not superseded_videos:
        return {"mode": "allow", "details": [], "excluded_locals": set(), "excluded_entries": [], "message": "", "partial_message": ""}

    first_detail = details[0]
    first_name = Path(first_detail["local"]).name
    if first_detail["reason"] == "truncated_duration":
        dur_min = float(first_detail.get("duration_seconds") or 0) / 60.0
        ref_sec = first_detail.get("reference_seconds")
        if ref_sec:
            summary_msg = (
                f"检测到异常短片残片（实测 {dur_min:.1f} 分钟，远低于参考正片 {float(ref_sec) / 60.0:.1f} 分钟），"
                f"已拦截交付：{first_name}"
            )
        else:
            thr_min = float(first_detail.get("threshold_seconds") or 0) / 60.0
            summary_msg = (
                f"检测到异常短片残片（实测 {dur_min:.1f} 分钟 < 阈值 {thr_min:.1f} 分钟），"
                f"已拦截交付：{first_name}"
            )
    elif first_detail["reason"] == "lower_priority":
        summary_msg = (
            f"媒体库已有更优版本（库内 {first_detail['library_score']} > 本批 {first_detail['incoming_score']}），"
            f"已跳过交付防止降级覆盖：{first_name}"
        )
    elif first_detail["reason"] == "identical_library_duplicate":
        summary_msg = (
            f"媒体库已存在完全相同的已归档文件（{first_detail['library_file']}，{first_detail['size']} 字节），"
            f"已跳过重复移交防止 Symedia 历史去重卡滞：{first_name}"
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
    # Never defer a confirmed truncated clip (avoid wasting 24h instant/OSS uploads on poison);
    # only quality-downgrade items that already touched cloud wait for pre-handoff quarantine.
    prunable_videos = [
        (c, d) for c, d in superseded_videos
        if d.get("reason") == "truncated_duration" or c["local"] not in defer_set
    ]
    prunable_details = [d for _, d in prunable_videos]
    if not prunable_videos:
        return {"mode": "allow", "details": [], "excluded_locals": set(), "excluded_entries": [], "message": "", "partial_message": ""}
    deferred_videos = [
        c for c, d in superseded_videos
        if d.get("reason") != "truncated_duration" and c["local"] in defer_set
    ]
    job_dl_hash = str((job or {}).get("download_hash") or "")
    kept_video_cands = [
        {
            "local": c["local"],
            "source": c.get("source") or c["local"],
            "history_id": c.get("history_id"),
            "download_hash": c.get("download_hash") or job_dl_hash,
            "media": c.get("media") or {},
        }
        for c in (kept_videos + deferred_videos)
    ]
    excluded_entries = [_build_entry_for_cleanup(c, config, existing_by_local, detail=d) for c, d in prunable_videos]
    for sub in subtitle_items:
        sub_cand = {
            "local": sub["local"],
            "source": sub.get("source") or sub["local"],
            "history_id": sub.get("history_id"),
            "download_hash": sub.get("download_hash") or job_dl_hash,
            "media": sub.get("media") or {},
        }
        if not subtitle_scope.matches(sub_cand, kept_video_cands):
            excluded_entries.append(_build_entry_for_cleanup(sub, config, existing_by_local, detail={"reason": "superseded_video_attachment"}))
    excluded_locals = {e["local"] for e in excluded_entries}
    trunc_count = sum(1 for d in prunable_details if d.get("reason") == "truncated_duration")
    dup_count = sum(1 for d in prunable_details if d.get("reason") == "identical_library_duplicate")
    if trunc_count == len(prunable_videos):
        partial_msg = (
            f"已拦截剔除 {trunc_count} 个异常短片残片（共 {len(excluded_entries)} 个文件），"
            f"继续交付其余 {len(kept_videos) + len(deferred_videos)} 个剧集"
        )
    elif trunc_count > 0:
        partial_msg = (
            f"已拦截剔除 {len(prunable_videos)} 个异常短片或重复/低规格剧集（含 {trunc_count} 个短片残片，共 {len(excluded_entries)} 个文件），"
            f"继续交付其余 {len(kept_videos) + len(deferred_videos)} 个剧集"
        )
    elif dup_count == len(prunable_videos):
        partial_msg = (
            f"已跳过 {dup_count} 个媒体库已存在的完全重复剧集（共 {len(excluded_entries)} 个文件），"
            f"继续交付其余 {len(kept_videos) + len(deferred_videos)} 个剧集"
        )
    else:
        partial_msg = (
            f"已防降级剔除 {len(prunable_videos)} 个低于媒体库、过期或完全重复剧集（共 {len(excluded_entries)} 个文件），"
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
