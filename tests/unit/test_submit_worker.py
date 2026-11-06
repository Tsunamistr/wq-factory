from wq_factory.db.alphas import create_alpha, mark_simulated
from wq_factory.db.checks import save_evaluation
from wq_factory.jobs.queue import JOB_SUBMIT, JobQueue
from wq_factory.jobs.submit_worker import SubmitWorker


def _prepare_alpha(config, tier):
    alpha = create_alpha(config, "rank(close)", {"region": "USA", "delay": 1})
    mark_simulated(config, alpha["id"], "PLATFORM1", {"id": "PLATFORM1"})
    save_evaluation(
        config,
        {
            "id": f"EV-{tier}",
            "alpha_id": alpha["id"],
            "hard_gate": "PASS" if tier in {"A", "B"} else "FAIL",
            "tier": tier,
            "quality_score": 0.5,
            "sharpe": 1.0,
            "fitness": 0.5,
            "returns": 0.05,
            "turnover": 0.2,
            "drawdown": 0.1,
            "margin": 0.0002,
            "checks_summary": {},
        },
    )
    return alpha


def test_dry_run_submit_succeeds(config):
    alpha = _prepare_alpha(config, "B")
    queue = JobQueue(config)
    job_id = queue.enqueue(
        JOB_SUBMIT,
        {"alpha_id": alpha["id"], "platform_alpha_id": "PLATFORM1", "tier": "B", "dry_run": True},
    )
    processed = SubmitWorker(config).run_once()
    assert processed == 1
    job = queue.get(job_id)
    assert job["status"] == "SUCCEEDED"

    from wq_factory.db.connection import connection

    with connection(config) as conn:
        row = conn.execute("SELECT status FROM submissions WHERE platform_alpha_id = 'PLATFORM1'").fetchone()
    assert row["status"] == "DRY_RUN"


def test_tier_c_cannot_submit(config):
    alpha = _prepare_alpha(config, "C")
    queue = JobQueue(config)
    job_id = queue.enqueue(
        JOB_SUBMIT,
        {"alpha_id": alpha["id"], "platform_alpha_id": "PLATFORM1", "tier": "C", "dry_run": True},
    )
    SubmitWorker(config).run_once()
    job = queue.get(job_id)
    assert job["status"] == "FAILED"

    from wq_factory.db.connection import connection

    with connection(config) as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM submissions").fetchone()["n"]
    assert count == 0
