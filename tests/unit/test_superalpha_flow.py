"""SuperAlpha day-roll and platform-quota handling."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo


class _FakeDailyLimitResponse:
    status_code = 403
    headers: dict[str, str] = {}
    text = '{"message": "Daily SuperAlpha submission limit reached"}'


class _FakeClient:
    def _url(self, path: str) -> str:
        return path

    def request_once(self, method: str, url: str, timeout: float = 60):
        return _FakeDailyLimitResponse()


def test_daily_limit_rejection_is_deferred():
    from wq_factory.research.superalpha_flow import _post_submit_and_follow

    result = _post_submit_and_follow(_FakeClient(), "TEST")
    assert result["submitted"] is False
    assert result.get("deferred") is True
    assert "quota" in result["reason"]


def test_platform_day_rolls_at_midnight_eastern(config, monkeypatch):
    import wq_factory.research.superalpha_flow as flow

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 23, 2, 30, tzinfo=ZoneInfo("America/New_York"))

    config.data.setdefault("superalpha", {})["daily_reset_hour"] = 0
    monkeypatch.setattr(flow, "datetime", FakeDateTime)
    # 02:30 ET belongs to Nov 23 once the day rolls at midnight ET; the old
    # 03:00 rule would still report Nov 22.
    assert flow.platform_day(config) == "2026-11-23"
