"""Time helpers. Store UTC, display Asia/Shanghai by default."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo


DEFAULT_TZ = ZoneInfo("Asia/Shanghai")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat(timespec="seconds")


def local_now(tz: ZoneInfo = DEFAULT_TZ) -> datetime:
    return utc_now().astimezone(tz)


def local_now_iso(tz: ZoneInfo = DEFAULT_TZ) -> str:
    return local_now(tz).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def to_local_str(value: str | datetime | None, tz: ZoneInfo = DEFAULT_TZ) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        parsed = parse_iso(value)
        if parsed is None:
            return value
        value = parsed
    return value.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def date_local(tz: ZoneInfo = DEFAULT_TZ) -> str:
    return local_now(tz).strftime("%Y-%m-%d")


def iso_week_local(tz: ZoneInfo = DEFAULT_TZ) -> str:
    now = local_now(tz)
    year, week, _ = now.isocalendar()
    return f"{year}-W{week:02d}"


def month_local(tz: ZoneInfo = DEFAULT_TZ) -> str:
    return local_now(tz).strftime("%Y-%m")
