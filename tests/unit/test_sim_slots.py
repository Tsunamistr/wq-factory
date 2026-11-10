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


def test_claim_does_not_overshoot_slot_budget(config):
    config.data.setdefault("simulation", {})["max_concurrency"] = 2
    queue = JobQueue(config)
    job_id = queue.enqueue(
        JOB_SIMULATE_BATCH,
        {"items": _items(4), "settings": {}},
    )
    # A 4-child batch cannot fit in 2 slots; it must stay queued untouched.
    assert claim_simulation_job(config, queue, [JOB_SIMULATE_BATCH]) is None
    job = queue.get(job_id)
    assert job["status"] == STATUS_QUEUED
    assert job["attempt"] == 0

    single_id = queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close)"})
    claimed = claim_simulation_job(config, queue, [JOB_SIMULATE_SINGLE])
    assert claimed is not None
    assert claimed["id"] == single_id


def test_claim_fills_remaining_slots(config):
    config.data.setdefault("simulation", {})["max_concurrency"] = 2
    queue = JobQueue(config)
    job_id = queue.enqueue(JOB_SIMULATE_BATCH, {"items": _items(2), "settings": {}})
    claimed = claim_simulation_job(config, queue, [JOB_SIMULATE_BATCH])
    assert claimed is not None
    assert claimed["id"] == job_id
    # Both children now occupy the budget.
    assert claim_simulation_job(config, queue, [JOB_SIMULATE_BATCH]) is None


def test_claim_drains_legacy_oversized_submitted_job(config):
    config.data.setdefault("simulation", {})["max_concurrency"] = 2
    queue = JobQueue(config)
    job_id = queue.enqueue(JOB_SIMULATE_BATCH, {"items": _items(4), "settings": {}})
    # A legacy job that already reached the platform may be drained alone so
    # its running children are not leaked; nothing else may start meanwhile.
    with connection(config) as conn:
        conn.execute(
            "UPDATE jobs SET platform_location = ?, status = ? WHERE id = ?",
            ("https://example.test/sim/legacy", STATUS_RETRY, job_id),
        )
    claimed = claim_simulation_job(config, queue, [JOB_SIMULATE_BATCH])
    assert claimed is not None
    assert claimed["id"] == job_id
    assert claim_simulation_job(config, queue, [JOB_SIMULATE_BATCH]) is None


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
