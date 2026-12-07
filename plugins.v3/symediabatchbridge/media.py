"""Notification metadata comes from the exact MP transfer records, without scraping."""

from pathlib import PurePosixPath
import re
from urllib.parse import urlsplit

from .ownership import SUBTITLES


SEASON_IN_PATH = re.compile(r"(?:^|/)(?:season[\s._-]*|s)(\d{1,3})(?=/|$)", re.I)
EPISODE_IN_PATH = re.compile(r"(?:^|[/_.\s-])(?:episode|ep|e)[\s._-]*(\d{1,4})(?=[\s._-]|$)", re.I)


def _resolve(media):
    """Stable host resolver; imported lazily so UI/history still load on V3."""
    from app.sdk.media import resolve_media_identity
    return resolve_media_identity(media=media)


def _source_value(source):
    return str(getattr(source, "value", source) or "").strip().casefold()


def _canonical_tmdb(media_id):
    """Resolve a legacy TMDB id through the host alias table.

    Native ``MediaSource.TMDB.value`` is ``themoviedb`` while legacy records
    usually spell it ``tmdb``. Both must compare as one source.
    """
    source, media_id = _resolve({"media_source": "tmdb", "media_id": media_id})
    if source and media_id:
        return _source_value(source), str(media_id).strip()
    return None, None


def media_identity(media):
    """Validated ``(media_source, media_id)`` from a dict or MP record."""
    if media is None:
        return None, None
    source, media_id = _resolve(media)
    if source and media_id:
        return _source_value(source), str(media_id).strip()
    return None, None


def work_identity(media):
    """Canonical source+ID, falling back only to a complete legacy TMDB id."""
    source, media_id = media_identity(media)
    if not (source and media_id):
        tmdbid = legacy_tmdbid(media)
        if tmdbid:
            source, media_id = _canonical_tmdb(tmdbid)
    return source, media_id


def same_work_identity(left, right):
    """True/False when both carry identity; None when comparison is inconclusive."""
    a, b = work_identity(left), work_identity(right)
    if a[0] and a[1] and b[0] and b[1]:
        return a == b
    return None


def legacy_tmdbid(media):
    """Only a complete, positive integer TMDB id is safe to backfill."""
    raw = media.get("tmdbid") if isinstance(media, dict) else getattr(media, "tmdbid", None)
    if isinstance(raw, bool) or raw is None:
        return ""
    text = str(raw).strip()
    return text if text.isdigit() and int(text) > 0 else ""


def migrate_identity(media):
    """Normalize one media dict; never invent a half pair or erase a record.

    A valid unified identity wins. A missing identity is backfilled only from a
    valid legacy TMDB id. Invalid/zero/half pairs are left byte-for-byte intact
    for manual review rather than guessed or cleared.
    """
    if not isinstance(media, dict):
        return media
    source, media_id = media_identity(media)
    if source and media_id:
        media["media_source"], media["media_id"] = source, media_id
        return media
    if "media_source" in media or "media_id" in media:
        return media
    tmdbid = legacy_tmdbid(media)
    if tmdbid:
        source, media_id = _canonical_tmdb(tmdbid)
        if source and media_id:
            media["media_source"], media["media_id"] = source, media_id
    return media


def _scalar(value):
    return value.strip() if isinstance(value, str) else ""


def _subtitle(*values):
    for value in values:
        if isinstance(value, str) and PurePosixPath(value.strip()).suffix.casefold() in SUBTITLES:
            return True
    return False


def _season_label(value):
    value = _scalar(value)
    if not value:
        return ""
    if value.isdigit() or re.fullmatch(r"[sS]\d{1,3}", value):
        return "S" + value.lstrip("sS").zfill(2)
    return value


def _episode_label(value):
    value = _scalar(value)
    if not value:
        return ""
    if value.isdigit() or re.fullmatch(r"[eE]\d{1,4}", value):
        return "E" + value.lstrip("eE").zfill(2)
    return value


def _video_members(job):
    """Video rows only; subtitle rows must never add a season/episode scope."""
    members = job.get("media_files")
    if isinstance(members, list):
        videos = [m for m in members if isinstance(m, dict)
                  and not _subtitle(m.get("file"), m.get("relative"), m.get("local"))
                  and _scalar(m.get("type")).casefold() not in ("subtitle", "字幕")]
        if videos:
            return videos
    files = job.get("files")
    if isinstance(files, list):
        return [entry for entry in files if isinstance(entry, dict)
                and not _subtitle(entry.get("relative"), entry.get("local"))]
    return []


def scope_context(job):
    """Season/episode context from actual video metadata or video paths only."""
    seasons, episodes = [], []
    for member in _video_members(job):
        season = _season_label(member.get("seasons"))
        if not season:
            for key in ("file", "relative", "local"):
                match = SEASON_IN_PATH.search(_scalar(member.get(key)))
                if match:
                    season = _season_label(match.group(1))
                    break
        episode = _episode_label(member.get("episodes"))
        if not episode:
            for key in ("file", "relative", "local"):
                match = EPISODE_IN_PATH.search(_scalar(member.get(key)))
                if match:
                    episode = _episode_label(match.group(1))
                    break
        if season and season.casefold() not in {item.casefold() for item in seasons}:
            seasons.append(season)
        if episode and episode.casefold() not in {item.casefold() for item in episodes}:
            episodes.append(episode)
    if not seasons and not episodes:
        return ""
    if not seasons:
        return "、".join(episodes[:8])
    label = "、".join(seasons[:6])
    if len(seasons) == 1 and episodes:
        label += " · " + "、".join(episodes[:8])
    return label


def history_media(row):
    result = {}
    for key in ("title", "type", "year", "category", "media_category_id", "seasons", "episodes", "image", "tmdbid"):
        value = row.get(key) if isinstance(row, dict) else getattr(row, key, None)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
            result[key] = str(value).strip()
    source, media_id = media_identity(row)
    if not (source and media_id):
        # Fresh V3 rows carry the unified pair. Only a complete legacy TMDB id
        # may be promoted here; the same id still supplies source-specific paths.
        tmdbid = legacy_tmdbid(row if isinstance(row, dict) else {"tmdbid": getattr(row, "tmdbid", None)})
        if tmdbid:
            source, media_id = _canonical_tmdb(tmdbid)
    if source and media_id:
        result["media_source"], result["media_id"] = source, media_id
    return result


def poster_url(value):
    try:
        parts = urlsplit(value or "")
        if parts.scheme in ("http", "https") and parts.hostname and not parts.username and not parts.password:
            return value
    except ValueError:
        pass
    return None


def notification_media(job, item):
    members = job.get("media_files", [])
    if item.get("file"):
        members = [member for member in members if member["file"] == item["file"]]
    groups = {}
    for member in members:
        if not member.get("title"):
            continue
        source, media_id = media_identity(member)
        if not (source and media_id):
            legacy = legacy_tmdbid(member)
            source, media_id = _canonical_tmdb(legacy) if legacy else (None, None)
        identity = (member.get("title", ""), member.get("year", ""), member.get("type", ""),
                    source or "", media_id or "")
        groups.setdefault(identity, []).append(member)
    if not groups:
        # Before a complete manifest exists, the first event identifies the work,
        # not the batch's episode range. Never report its single episode as all episodes.
        media = job.get("media", {})
        label = media.get("title") or job["title"]
        if media.get("year"):
            label += " (" + media["year"] + ")"
        if media.get("type"):
            label += " · " + media["type"]
        return [label], poster_url(media.get("image"))
    lines, image = [], None
    for (title, year, kind, _source, _media_id), rows in groups.items():
        label = title + (" (" + year + ")" if year else "")
        if kind:
            label += " · " + kind
        # Keep MP's per-file ranges and gaps; subtitles cannot inflate episode counts.
        videos = [r for r in rows if not _subtitle(r.get("file"), r.get("relative"), r.get("local"))]
        scopes = sorted({_scalar(r.get("seasons")) + _scalar(r.get("episodes"))
                         for r in videos} - {""}) if videos else []
        if scopes:
            label += " · " + "、".join(scopes[:12])
            if len(scopes) > 12:
                label += f" 等 {len(scopes)} 项"
        lines.append(label)
        if len(groups) == 1:
            image = next((poster_url(r.get("image")) for r in rows if poster_url(r.get("image"))), None)
    return lines, image
