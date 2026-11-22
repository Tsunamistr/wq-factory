"""Tests for platform-slot reservation and 429 backoff helpers."""

from __future__ import annotations

import json

from wq_factory.db.connection import connection
from wq_factory.jobs.queue import (
    JOB_SIMULATE_BATCH,
    JOB_SIMULATE_SINGLE,
    STATUS_QUEUED,
    STATUS_RETRY,
    JobQueue,
    claim_simulation_job,
    set_simulation_cooldown,
    simulation_cooldown,
)


def _items(count: int) -> list[dict[str, str]]:
    return [
        {"alpha_id": f"A-{index}", "expression": f"rank(close) + {index}"}
        for index in range(count)
    ]


def test_batch_counts_as_one_request(config):
    config.data.setdefault("simulation", {})["max_concurrency"] = 2
    queue = JobQueue(config)
    batch_id = queue.enqueue(
        JOB_SIMULATE_BATCH,
        {"items": _items(8), "settings": {}},
    )
    # An 8-child multi-simulation is ONE platform request, so it fits.
    claimed = claim_simulation_job(config, queue, [JOB_SIMULATE_BATCH])
    assert claimed is not None
    assert claimed["id"] == batch_id

    single_id = queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close)"})
    second = claim_simulation_job(config, queue, [JOB_SIMULATE_SINGLE])
    assert second is not None
    assert second["id"] == single_id

    # Two requests are in flight; a third must wait.
    queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close) + 1"})
    assert claim_simulation_job(config, queue, [JOB_SIMULATE_SINGLE]) is None


def test_super_slots_are_separate_from_regular(config):
    """A full regular pool must not block a SuperAlpha request."""
    from wq_factory.jobs.queue import JOB_SUPER_SIMULATE

    config.data.setdefault("simulation", {})["max_concurrency"] = 1
    config.data.setdefault("superalpha", {})["simulation_concurrency"] = 3
    queue = JobQueue(config)
    queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close)"})
    assert (
        claim_simulation_job(config, queue, [JOB_SIMULATE_SINGLE], count_super=False)
        is not None
    )
    super_id = queue.enqueue(
        JOB_SUPER_SIMULATE,
        {
            "variant_id": "SAV-test",
            "selection": "own",
            "combo": "combo_a",
            "settings": {},
        },
    )
    claimed = claim_simulation_job(
        config,
        queue,
        [JOB_SUPER_SIMULATE],
        include_waiting=False,
        max_slots=3,
        count_regular=False,
    )
    assert claimed is not None
    assert claimed["id"] == super_id


def test_active_slots_counts_requests_not_children(config):
    from wq_factory.jobs.queue import active_simulation_slots

    queue = JobQueue(config)
    batch_id = queue.enqueue(JOB_SIMULATE_BATCH, {"items": _items(8), "settings": {}})
    claim_simulation_job(config, queue, [JOB_SIMULATE_BATCH])
    assert active_simulation_slots(config) == 1
    assert queue.get(batch_id)["status"] == "RUNNING"


def test_combine_small_batches(config):
    queue = JobQueue(config)
    settings = {"region": "USA", "neutralization": "INDUSTRY"}
    single_ids = []
    for index in range(5):
        single_ids.append(
            queue.enqueue(
                JOB_SIMULATE_SINGLE,
                {
                    "alpha_id": f"A-{index}",
                    "expression": f"rank(close) + {index}",
                    "settings": settings,
                },
            )
        )
    other = queue.enqueue(
        JOB_SIMULATE_SINGLE,
        {
            "alpha_id": "A-other",
            "expression": "rank(open)",
            "settings": {"region": "EUR", "neutralization": "INDUSTRY"},
        },
    )
    assert queue.combine_small_batches(3) == 2

    with connection(config) as conn:
        rows = conn.execute(
            "SELECT id, status, payload_json FROM jobs WHERE job_type = ?",
            (JOB_SIMULATE_BATCH,),
        ).fetchall()
    sizes = sorted(len(json.loads(row["payload_json"])["items"]) for row in rows)
    assert sizes == [2, 3]
    for job_id in single_ids:
        assert queue.get(job_id)["status"] == "CANCELLED"
    # The single with different settings has no partner and stays queued.
    assert queue.get(other)["status"] == STATUS_QUEUED


def test_split_oversized_batches(config):
    queue = JobQueue(config)
    original = queue.enqueue(
        JOB_SIMULATE_BATCH,
        {"items": _items(5), "settings": {"region": "USA"}},
    )
    assert queue.split_oversized_batches(2) == 1

    with connection(config) as conn:
        rows = conn.execute(
            "SELECT id, status, payload_json FROM jobs WHERE job_type = ?",
            (JOB_SIMULATE_BATCH,),
        ).fetchall()
    chunks = [
        json.loads(row["payload_json"])["items"]
        for row in rows
        if row["status"] == STATUS_QUEUED
    ]
    assert sorted(len(chunk) for chunk in chunks) == [1, 2, 2]
    assert queue.get(original)["status"] == "CANCELLED"


def test_defer_preserves_attempt_budget(config):
    queue = JobQueue(config)
    job_id = queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close)"}, max_attempts=2)
    queue.claim_next([JOB_SIMULATE_SINGLE])
    queue.defer(job_id, "HTTP 429", delay_seconds=0)
    job = queue.get(job_id)
    assert job["status"] == STATUS_RETRY
    assert job["attempt"] in (0, 1)
    queue.claim_next([JOB_SIMULATE_SINGLE])
    queue.defer(job_id, "HTTP 429", delay_seconds=0)
    assert queue.get(job_id)["status"] == STATUS_RETRY


def test_simulation_cooldown_writer(config):
    set_simulation_cooldown(config, 60, reason="test")
    cooldown = simulation_cooldown(config)
    assert cooldown is not None
    assert cooldown["reason"] == "test"


def test_slot_release_grace_delays_next_submit():
    import time

    from wq_factory.platform.client import (
        _wait_submit_gap,
        note_simulation_slot_release,
    )

    note_simulation_slot_release()
    started = time.monotonic()
    _wait_submit_gap(0, 0.25)
    assert time.monotonic() - started >= 0.2



class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def test_stalled_simulation_progress_is_detected(config, monkeypatch):
    from wq_factory.jobs.sim_worker import SimWorker

    config.data.setdefault("simulation", {})["stall_seconds"] = 60
    worker = SimWorker(config)
    job_id = worker.queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close)"})
    job = {"id": job_id, "job_type": JOB_SIMULATE_SINGLE, "platform_location": None}
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        "wq_factory.jobs.sim_worker.time.time", lambda: clock["now"]
    )

    # First observation starts the tracker; a moving progress resets it.
    assert worker._stalled(job, _FakeResponse({"progress": 0.1})) is False
    clock["now"] = 1030.0
    assert worker._stalled(job, _FakeResponse({"progress": 0.1})) is False
    clock["now"] = 1031.0
    assert worker._stalled(job, _FakeResponse({"progress": 0.2})) is False
    clock["now"] = 1092.0
    assert worker._stalled(job, _FakeResponse({"progress": 0.2})) is True
