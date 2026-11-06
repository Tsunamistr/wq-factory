"""Quota-cycle helpers.

The platform resets simulation quota at a fixed moment (EST midnight). The
X-Ratelimit-Reset header gives seconds until that moment. We align the daily
submission cutoff to that reset time instead of a wall-clock date.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from ..config import Config
from ..db.quota import latest_quota
from ..utils.time import DEFAULT_TZ, local_now, parse_iso, utc_now


def reset_at(config: Config) -> datetime | None:
    snapshot = latest_quota(config)
    if not snapshot:
        return None
    captured = parse_iso(snapshot.get("captured_at"))
    reset_seconds = snapshot.get("reset_seconds")
    if captured is None or reset_seconds is None:
        return None
    try:
        return captured + timedelta(seconds=int(reset_seconds))
    except (TypeError, ValueError):
        return None


def next_reset(config: Config, now: datetime | None = None) -> datetime:
    now = now or utc_now()
    reset = reset_at(config)
    if reset is None:
        # Fallback: next occurrence of the configured cutoff time.
        cutoff = str(config.get("submission.cutoff_time", "20:00"))
        hour, minute = [int(part) for part in cutoff.split(":", 1)]
        local = local_now().replace(hour=hour, minute=minute, second=0, microsecond=0)
        if local <= local_now():
            local += timedelta(days=1)
        return local
    while reset <= now:
        reset += timedelta(days=1)
    return reset


def cycle_start(config: Config, now: datetime | None = None) -> datetime:
    return next_reset(config, now) - timedelta(days=1)


def completed_cycle_end(config: Config, now: datetime | None = None) -> datetime:
    """The most recent cycle boundary that has already passed."""
    return next_reset(config, now) - timedelta(days=1)


def completed_cycle_start(config: Config, now: datetime | None = None) -> datetime:
    return completed_cycle_end(config, now) - timedelta(days=1)


def completed_cycle_key(config: Config, now: datetime | None = None) -> str:
    end = completed_cycle_end(config, now).astimezone(DEFAULT_TZ)
    return end.strftime("%Y-%m-%dT%H:%M")


def cutoff_at(config: Config, now: datetime | None = None) -> datetime:
    lead = int(config.get("submission.cutoff_lead_seconds", 300))
    return next_reset(config, now) - timedelta(seconds=lead)


def cutoff_reached(config: Config, now: datetime | None = None) -> bool:
    now = now or utc_now()
    return now >= cutoff_at(config, now)


def cycle_key(config: Config, now: datetime | None = None) -> str:
    end = next_reset(config, now).astimezone(DEFAULT_TZ)
    return end.strftime("%Y-%m-%dT%H:%M")


def status(config: Config, now: datetime | None = None) -> dict:
    now = now or utc_now()
    end = next_reset(config, now)
    start = end - timedelta(days=1)
    completed_end = completed_cycle_end(config, now)
    return {
        "cycle_start": start.isoformat(timespec="seconds"),
        "cycle_end": end.isoformat(timespec="seconds"),
        "cycle_key": cycle_key(config, now),
        "completed_cycle_start": (completed_end - timedelta(days=1)).isoformat(timespec="seconds"),
        "completed_cycle_end": completed_end.isoformat(timespec="seconds"),
        "completed_cycle_key": completed_cycle_key(config, now),
        "cutoff_at": cutoff_at(config, now).isoformat(timespec="seconds"),
        "cutoff_reached": cutoff_reached(config, now),
        "seconds_to_reset": max(0, int((end - now).total_seconds())),
    }
