"""Platform request-budget accounting and check polling backoff."""

from __future__ import annotations

from datetime import timedelta

from wq_factory.jobs.check_worker import CheckWorker
from wq_factory.platform.client import note_rate_limit, rate_limit_state
from wq_factory.utils.time import utc_now


class _Response:
    def __init__(self, headers):
        self.headers = headers


def test_rate_limit_state_tracks_platform_headers():
    note_rate_limit(
        _Response(
            {
                "X-RateLimit-Limit-Hour": "2000",
                "X-RateLimit-Remaining-Hour": "1500",
                "RateLimit-Reset": "600",
            }
        )
    )
    state = rate_limit_state()
    assert state["limit"] == 2000.0
    assert state["remaining"] == 1500.0
    assert state["reset"] == 600.0


def test_rate_limit_state_ignores_missing_headers():
    before = rate_limit_state()
    note_rate_limit(_Response({}))
    assert rate_limit_state() == before


def test_check_poll_backoff_grows_with_age(config):
    worker = CheckWorker(config, concurrency=1)
    fresh = {"started_at": utc_now().isoformat()}
    assert worker._poll_seconds(fresh) == 60

    old = {"started_at": (utc_now() - timedelta(minutes=10)).isoformat()}
    assert worker._poll_seconds(old) == 120

    stale = {"started_at": (utc_now() - timedelta(minutes=45)).isoformat()}
    assert worker._poll_seconds(stale) == 900
