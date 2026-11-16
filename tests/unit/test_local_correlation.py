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


def _series_from_returns(returns: list[float]) -> dict[str, float]:
    start = datetime(2020, 1, 1)
    value = 0.0
    series = {}
    for index, ret in enumerate(returns):
        value += ret
        date = (start + timedelta(days=index)).strftime("%Y-%m-%d")
        series[date] = value
    return series


def test_pnl_quality_accepts_steady_curve():
    series = _series_from_returns([0.5 + ((index * 7) % 11) * 0.1 for index in range(500)])
    from wq_factory.evaluation.local_correlation import pnl_quality

    quality = pnl_quality(series)
    assert quality["spike"] is False


def test_pnl_quality_flags_flat_then_jump():
    from wq_factory.evaluation.local_correlation import pnl_quality

    returns = [0.01] * 400 + [10.0] * 40
    quality = pnl_quality(_series_from_returns(returns))
    assert quality["spike"] is True
    assert quality["best_month_share"] > 0.5


def test_pnl_quality_flags_one_month_dominance():
    from wq_factory.evaluation.local_correlation import pnl_quality

    returns = [0.01] * 300 + [20.0] * 22 + [0.01] * 100
    quality = pnl_quality(_series_from_returns(returns))
    assert quality["spike"] is True


def test_save_pnl_record_roundtrip(config):
    from wq_factory.evaluation.local_correlation import load_saved_pnls, save_pnl_record

    series = {"2024-01-01": 0.0, "2024-01-02": 1.0, "2024-01-03": 3.0}
    save_pnl_record(config, "ABC123", series, region="GLB", pp=True)
    saved = load_saved_pnls(config)
    assert saved["ABC123"]["region"] == "GLB"
    assert saved["ABC123"]["pp"] is True
    assert saved["ABC123"]["pnl"]["2024-01-03"] == 3.0
