from wq_factory.db.connection import connection
from wq_factory.jobs.queue import (
    JOB_SIMULATE_SINGLE,
    STATUS_QUEUED,
    STATUS_RETRY,
    STATUS_SUCCEEDED,
    STATUS_WAITING,
    JobQueue,
)


def test_enqueue_and_claim(config):
    queue = JobQueue(config)
    job_id = queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close)"})
    job = queue.get(job_id)
    assert job["status"] == STATUS_QUEUED

    claimed = queue.claim_next([JOB_SIMULATE_SINGLE])
    assert claimed is not None
    assert claimed["id"] == job_id
    assert claimed["status"] == "RUNNING"
    assert claimed["attempt"] == 1


def test_idempotency(config):
    queue = JobQueue(config)
    first = queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close)"}, idempotency_key="k1")
    second = queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close)"}, idempotency_key="k1")
    assert first == second

    with connection(config) as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"]
    assert count == 1


def test_waiting_resume_and_success(config):
    queue = JobQueue(config)
    job_id = queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close)"})
    job = queue.claim_next([JOB_SIMULATE_SINGLE])
    assert job is not None

    queue.mark_waiting(job_id, "2000-01-01T00:00:00+00:00", platform_location="https://example.test/sim/1")
    waiting = queue.get(job_id)
    assert waiting["status"] == STATUS_WAITING
    assert waiting["platform_location"].endswith("/1")

    resumed = queue.claim_next_waiting([JOB_SIMULATE_SINGLE])
    assert resumed is not None
    assert resumed["_resumed"] is True

    queue.mark_succeeded(job_id, {"alpha": "ABC"})
    done = queue.get(job_id)
    assert done["status"] == STATUS_SUCCEEDED


def test_retry_then_dead(config):
    queue = JobQueue(config)
    job_id = queue.enqueue(JOB_SIMULATE_SINGLE, {"expression": "rank(close)"}, max_attempts=2)
    queue.claim_next([JOB_SIMULATE_SINGLE])
    status = queue.mark_failed(job_id, "boom", retry=True, retry_delay_seconds=0)
    assert status == STATUS_RETRY
    queue.claim_next([JOB_SIMULATE_SINGLE])
    status = queue.mark_failed(job_id, "boom again", retry=True, retry_delay_seconds=0)
    assert status == "DEAD_LETTER"
