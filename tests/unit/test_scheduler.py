from wq_factory.jobs.queue import JobQueue
from wq_factory.scheduler import Scheduler


def test_scheduler_plans_one_batch(config):
    config.data.setdefault("research", {}).update(
        {
            "daily_batch_limit": 1,
            "daily_simulation_budget": 10,
            "region_priority": ["USA"],
            "category_rotation": ["fundamental"],
        }
    )
    config.data.setdefault("simulation", {}).update(
        {"batch_size": 2, "batch_concurrency": 1}
    )
    scheduler = Scheduler(config, dry_run=False)
    result = scheduler.tick()
    assert result["direction"]
    assert result["planned_batches"] == 1

    jobs = JobQueue(config).list()
    assert len([job for job in jobs if job["job_type"] == "SIMULATE_BATCH"]) == 1
    assert len([job for job in jobs if job["job_type"] == "SIMULATE_BATCH"]) == 1


def test_scheduler_dry_run_does_not_enqueue(config):
    config.data.setdefault("research", {}).update({"daily_batch_limit": 1})
    scheduler = Scheduler(config, dry_run=True)
    result = scheduler.tick()
    assert result["planned_batches"] == 0
    assert JobQueue(config).list() == []
