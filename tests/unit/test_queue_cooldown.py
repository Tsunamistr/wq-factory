"""Tests for the manual simulation cooldown marker."""

from __future__ import annotations

import json
from datetime import timedelta

from wq_factory.jobs.queue import simulation_cooldown
from wq_factory.utils.time import utc_now


def test_simulation_cooldown_expires(config):
    path = config.data_dir / "SIM_COOLDOWN"
    future = (utc_now() + timedelta(minutes=10)).isoformat(timespec="seconds")
    path.write_text(json.dumps({"until": future, "reason": "test"}), encoding="utf-8")
    assert simulation_cooldown(config) is not None

    path.write_text(
        json.dumps(
            {"until": (utc_now() - timedelta(minutes=1)).isoformat(timespec="seconds")}
        ),
        encoding="utf-8",
    )
    assert simulation_cooldown(config) is None
    assert not path.exists()
