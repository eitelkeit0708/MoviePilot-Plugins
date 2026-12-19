"""Completion policy for subscriptions created by this plugin instance."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.schemas.types import MediaType
from app.sdk.config import settings
from app.sdk.media import resolve_media_identity


SUBSCRIPTION_DAYS = {"movie_subscription_days": 360, "full_subscription_days": 180, "episode_subscription_days": 90}
WASH_DAYS = {key.replace("_subscription_", "_wash_"): days // 2 for key, days in SUBSCRIPTION_DAYS.items()}


def _configured_tzinfo():
    tz_name = str(getattr(settings, "TZ", None) or "").strip()
    if not tz_name:
        return None
    try:
        return ZoneInfo(tz_name)
    except Exception:
        pass
    try:
        import pytz

        return pytz.timezone(tz_name)
    except Exception:
        return None


def current_local_now():
    """Return current wall-clock datetime in MoviePilot's configured TZ (naive)."""
    tz = _configured_tzinfo()
    if tz is not None:
        return datetime.now(tz).replace(tzinfo=None)
    return datetime.now()


def parse_local_datetime(value):
    """Parse ISO datetime or pass datetime through, normalizing aware values to MP's TZ (naive)."""
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is not None:
        tz = _configured_tzinfo()
        if tz is not None:
            return dt.astimezone(tz).replace(tzinfo=None)
        return dt.astimezone().replace(tzinfo=None)
    return dt


def wash_days(value, default):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def parse_date(value):
    try:
        return date.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def library_missing(subscribe, media, library, media_chain):
    """Return missing target episodes (0 for a movie), or None for unverified coverage."""
    identity = resolve_media_identity(media_source=subscribe.media_source, media_id=subscribe.media_id)
    media_type = MediaType(subscribe.type)
    if not all(identity) or not media or media.type != media_type or resolve_media_identity(media=media) != identity:
        return None
    if subscribe.episode_group:
        # This plugin creates standard seasons. An edited episode group needs its own mapping.
        return None
    expected = {0}
    if media_type == MediaType.TV:
        total = subscribe.total_episode or 0
        if subscribe.season is None or (subscribe.start_episode or 1) != 1 or total <= 0:
            return None
        expected = set(range(1, total + 1))

    exists = media_chain.media_exists(mediainfo=media)
    if not exists or exists.type != media_type or not exists.server or not exists.itemid:
        return None
    item = library.iteminfo(exists.server, exists.itemid)
    if not item or resolve_media_identity(media_source=item.media_source, media_id=item.media_id) != identity:
        return None
    if media_type == MediaType.MOVIE:
        return set()
    return expected.difference((exists.seasons or {}).get(subscribe.season, []))


def ready_to_finish(subscribe, media, library, media_chain, today):
    """Require a positive match in the media server and a closed release scope."""
    if library_missing(subscribe, media, library, media_chain) != set():
        return False
    return release_finished(subscribe, media, media_chain, today)


def release_finished_on(subscribe, media, media_chain, today):
    """Return the verified release/finale date when scope is closed, or None if unfinished/unverified."""
    if subscribe.type == MediaType.MOVIE.value:
        released = parse_date(media.release_date)
        return released if (released and released <= today) else None

    if not media.tmdb_id:
        return None
    season = getattr(subscribe, "season", None)
    total_episode = getattr(subscribe, "total_episode", None)
    if season is None or isinstance(total_episode, bool) or not isinstance(total_episode, int) or total_episode <= 0:
        return None
    tmdb_id = int(media.tmdb_id)
    series = media_chain.tmdb_info(tmdb_id, MediaType.TV) or {}
    if series.get("id") != tmdb_id:
        return None
    next_episode = series.get("next_episode_to_air") or {}
    if next_episode and (next_episode.get("season_number") is None or next_episode["season_number"] <= season):
        return None
    last = series.get("last_episode_to_air") or {}
    last_season = last.get("season_number")
    last_aired = parse_date(last.get("air_date"))
    terminal_series = series.get("status") in {"Ended", "Canceled"} and series.get("in_production") is not True
    if not last_aired or last_aired > today or last_season is None or last_season < season:
        return None
    if last_season == season and last.get("episode_number") != total_episode:
        return None
    if last_season == season and last.get("episode_type") == "mid_season":
        return None

    declared = next((row.get("episode_count") for row in (series.get("seasons") or [])
                     if row.get("season_number") == season), None)
    if declared != total_episode:
        return None
    detail = media_chain.tmdb_info(tmdb_id, MediaType.TV, season=season) or {}
    expected = set(range(1, total_episode + 1))
    rows = detail.get("episodes") or []
    episodes = {row.get("episode_number"): parse_date(row.get("air_date")) for row in rows}
    if (detail.get("season_number") != season or len(rows) != len(expected) or set(episodes) != expected
            or not all(aired and aired <= today for aired in episodes.values())):
        return None
    if any(row["episode_number"] == max(expected) and row.get("episode_type") == "mid_season" for row in rows):
        return None
    finales = {row["episode_number"] for row in rows if row.get("episode_type") == "finale"}
    if not (terminal_series or last_season > season or finales == {max(expected)}):
        return None
    return max(episodes.values())


def release_finished(subscribe, media, media_chain, today):
    return release_finished_on(subscribe, media, media_chain, today) is not None


def library_wash_window_expired(finished_on, days, today):
    """Return True when a finished release has already aged past the configured wash window."""
    if finished_on is None or isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        return False
    return today >= finished_on + timedelta(days=days)


def wash_due(ready_since, last_update, days, now):
    """Start at verified completeness, and extend after later download activity."""
    if not days:
        return False
    anchor = parse_local_datetime(ready_since)
    now_dt = parse_local_datetime(now)
    if anchor is None or now_dt is None:
        return False
    if last_update:
        updated = parse_local_datetime(last_update)
        if updated is not None:
            anchor = max(anchor, updated)
    return now_dt >= anchor + timedelta(days=days)
