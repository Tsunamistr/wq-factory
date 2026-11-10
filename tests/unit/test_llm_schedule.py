"""Tests for DeepSeek peak/off-peak LLM scheduling."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from wq_factory.llm.schedule import is_peak, next_off_peak, status

TZ = ZoneInfo("Asia/Shanghai")


def _dt(day: int, hour: int, minute: int = 0) -> datetime:
    # November 2026: Nov 9 is Monday.
    return datetime(2026, 11, day, hour, minute, tzinfo=TZ)


def test_weekday_peak_windows(config):
    config.data["llm"] = {
        "peak_pause": True,
        "peak_windows": ["09:00-12:00", "14:00-18:00"],
        "peak_weekdays": [0, 1, 2, 3, 4],
    }
    assert is_peak(config, _dt(9, 10)) is True
    assert is_peak(config, _dt(9, 12)) is False
    assert is_peak(config, _dt(9, 13)) is False
    assert is_peak(config, _dt(9, 15)) is True
    assert is_peak(config, _dt(9, 18)) is False


def test_weekend_and_holiday_are_off_peak(config):
    config.data["llm"] = {
        "peak_pause": True,
        "peak_windows": ["09:00-12:00"],
        "peak_weekdays": [0, 1, 2, 3, 4],
        "holidays": ["2026-11-10"],
    }
    assert is_peak(config, _dt(14, 10)) is False  # Saturday
    assert is_peak(config, _dt(10, 10)) is False  # configured holiday


def test_next_off_peak(config):
    config.data["llm"] = {
        "peak_pause": True,
        "peak_windows": ["09:00-12:00", "14:00-18:00"],
        "peak_weekdays": [0, 1, 2, 3, 4],
    }
    upcoming = next_off_peak(config, _dt(9, 10, 30))
    assert upcoming is not None
    assert upcoming.strftime("%H:%M") == "12:00"
    assert status(config, _dt(9, 10))["peak"] is True
