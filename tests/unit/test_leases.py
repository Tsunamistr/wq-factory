"""Tests for maintenance leases and interval gating."""

from __future__ import annotations

from wq_factory.db.leases import acquire_lease


def test_lease_refresh_can_be_disabled(config):
    key = dict(
        config=config,
        worker="research-a",
        dataset_id="__llm_brief__",
        region="GLOBAL",
        delay=0,
        universe="",
        ttl_seconds=600,
    )
    assert acquire_lease(**key) is True
    # Same worker must not refresh the maintenance lease during the interval.
    assert acquire_lease(**key, refresh_existing=False) is False
    # Another worker also cannot claim it.
    other = dict(key)
    other["worker"] = "research-b"
    assert acquire_lease(**other, refresh_existing=False) is False
    # Normal dataset leases keep the existing refresh behaviour.
    assert acquire_lease(**key) is True
