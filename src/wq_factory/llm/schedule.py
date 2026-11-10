"""LLM peak/off-peak scheduling.

DeepSeek prices API tokens higher during weekday peak windows (currently
09:00-12:00 and 14:00-18:00 Asia/Shanghai; weekends are off-peak).  The factory
can pause LLM agents during those windows and keep filling the simulation pool
with deterministic generators, then resume LLM research in the cheaper window.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..config import Config
from ..utils.time import DEFAULT_TZ, utc_now

_WINDOW = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$")
_DEFAULT_WINDOWS = ("09:00-12:00", "14:00-18:00")
_DEFAULT_WEEKDAYS = (0, 1, 2, 3, 4)  # Python Monday=0


def _minutes(hour: int, minute: int) -> int:
    return max(0, min(hour, 23)) * 60 + max(0, min(minute, 59))


def _windows(config: Config) -> list[tuple[int, int]]:
    raw = config.get("llm.peak_windows") or list(_DEFAULT_WINDOWS)
    parsed: list[tuple[int, int]] = []
    for item in raw:
        match = _WINDOW.match(str(item or "").strip())
        if not match:
            continue
        start = _minutes(int(match.group(1)), int(match.group(2)))
        end = _minutes(int(match.group(3)), int(match.group(4)))
        if start != end:
            parsed.append((start, end))
    return parsed or [
        (_minutes(9, 0), _minutes(12, 0)),
        (_minutes(14, 0), _minutes(18, 0)),
    ]


def _timezone(config: Config) -> ZoneInfo:
    name = str(config.get("llm.timezone") or "Asia/Shanghai")
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return DEFAULT_TZ


def is_peak(config: Config, now: datetime | None = None) -> bool:
    if not bool(config.get("llm.peak_pause", True)):
        return False
    local = (now or utc_now()).astimezone(_timezone(config))
    weekdays = {
        int(item)
        for item in (config.get("llm.peak_weekdays") or _DEFAULT_WEEKDAYS)
    }
    if local.weekday() not in weekdays:
        return False
    holidays = {str(item) for item in (config.get("llm.holidays") or [])}
    if local.date().isoformat() in holidays:
        return False
    minute = local.hour * 60 + local.minute
    for start, end in _windows(config):
        if start <= end:
            if start <= minute < end:
                return True
        elif minute >= start or minute < end:
            return True
    return False


def llm_allowed(config: Config, now: datetime | None = None) -> bool:
    return not is_peak(config, now)


def next_off_peak(config: Config, now: datetime | None = None) -> datetime | None:
    """Return the next off-peak instant, or None when already allowed."""
    current = (now or utc_now()).astimezone(_timezone(config))
    if not is_peak(config, current):
        return None
    # Minute scan is bounded and used only for status/UI output.
    for _ in range(8 * 24 * 60):
        current += timedelta(minutes=1)
        if not is_peak(config, current):
            return current
    return None


class LLMSchedule:
    """Small object attached to ChatClient for cheap per-request gating."""

    def __init__(self, config: Config):
        self.config = config

    def allowed(self, now: datetime | None = None) -> bool:
        return llm_allowed(self.config, now)

    def status(self, now: datetime | None = None) -> dict[str, Any]:
        return status(self.config, now)


def status(config: Config, now: datetime | None = None) -> dict[str, Any]:
    local = (now or utc_now()).astimezone(_timezone(config))
    peak = is_peak(config, local)
    upcoming = next_off_peak(config, local)
    return {
        "peak_pause": bool(config.get("llm.peak_pause", True)),
        "timezone": str(config.get("llm.timezone") or "Asia/Shanghai"),
        "now_cst": local.strftime("%Y-%m-%d %H:%M:%S"),
        "weekday": local.strftime("%A"),
        "peak": peak,
        "llm_allowed": not peak,
        "peak_windows": [
            f"{(start // 60):02d}:{(start % 60):02d}-{(end // 60):02d}:{(end % 60):02d}"
            for start, end in _windows(config)
        ],
        "peak_weekdays": list(
            config.get("llm.peak_weekdays") or _DEFAULT_WEEKDAYS
        ),
        "holidays": list(config.get("llm.holidays") or []),
        "next_off_peak_cst": (
            upcoming.strftime("%Y-%m-%d %H:%M:%S") if upcoming else None
        ),
    }
