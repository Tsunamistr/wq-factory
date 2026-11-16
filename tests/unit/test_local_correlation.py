"""Tests for the local PnL-based correlation prefilter."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from wq_factory.evaluation.local_correlation import (
    _returns,
    correlation,
    is_power_pool_alpha,
)


def _series(offset: float = 0.0, reverse: bool = False) -> dict[str, float]:
    start = datetime(2024, 1, 1)
    values = {}
    for index in range(120):
        date = (start + timedelta(days=index)).strftime("%Y-%m-%d")
        values[date] = float(index % 5) * (-1 if reverse else 1) + offset
    return values


def test_returns_are_daily_pnl_differences():
    pnl = {"2024-01-01": 1.0, "2024-01-02": 3.0, "2024-01-03": 2.0}
    returns = _returns(pnl)
    assert returns == {"2024-01-02": 2.0, "2024-01-03": -1.0}


def test_correlation_bounds():
    base = _series()
    assert correlation(_returns(base), _returns(_series(offset=10.0))) == pytest.approx(1.0)
    assert correlation(_returns(base), _returns(_series(reverse=True))) == pytest.approx(-1.0)


def test_correlation_needs_overlap():
    base = _returns(_series())
    short = dict(list(base.items())[:10])
    assert correlation(base, short) is None


def test_power_pool_detection_from_classifications_and_tag():
    assert is_power_pool_alpha(
        {"classifications": [{"id": "POWER_POOL:POWER_POOL_ELIGIBLE"}]}
    )
    assert is_power_pool_alpha({"classifications": [{"name": "Power Pool Alpha"}]})
    assert is_power_pool_alpha({"tags": ["PowerPoolSelected"]})
    assert not is_power_pool_alpha({"tags": ["other"]})
