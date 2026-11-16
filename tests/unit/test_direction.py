from datetime import timedelta

from wq_factory.policies.direction import (
    activate_direction,
    create_direction,
    evaluate_switch,
    get_active_direction,
    record_submittable,
    switch_to,
)
from wq_factory.utils.time import utc_now


def test_create_and_activate_direction(config):
    direction = create_direction(
        config,
        region="USA",
        delay=1,
        universe="TOP3000",
        dataset_family="fundamental",
        target_pyramids=["USA/D1/FUNDAMENTAL"],
    )
    assert direction["status"] == "CANDIDATE"
    active = activate_direction(config, direction["id"])
    assert active["status"] == "ACTIVE"
    assert get_active_direction(config)["id"] == direction["id"]


def test_activate_closes_previous_active(config):
    first = create_direction(
        config, region="USA", delay=1, universe="TOP3000", dataset_family="fundamental"
    )
    activate_direction(config, first["id"])
    second = create_direction(
        config, region="EUR", delay=1, universe="TOP2500", dataset_family="analyst"
    )
    activate_direction(config, second["id"])

    from wq_factory.policies.direction import get_direction, list_directions

    assert get_active_direction(config)["id"] == second["id"]
    assert [item["id"] for item in list_directions(config, status="ACTIVE")] == [second["id"]]
    assert get_direction(config, first["id"])["status"] == "ABANDONED"


def test_switch_when_pyramid_lit(config):
    first = create_direction(config, region="USA", delay=1, universe="TOP3000", dataset_family="fundamental")
    activate_direction(config, first["id"])
    from wq_factory.policies.direction import update_direction

    update_direction(config, first["id"], pyramids_lit=1)
    updated = get_active_direction(config)
    result = evaluate_switch(config, updated, now=utc_now())
    assert result["should_switch"] is True
    assert result["reason"] == "pyramid_lit"

    second = create_direction(config, region="USA", delay=1, universe="TOP3000", dataset_family="value")
    switch_to(config, second["id"], "pyramid_lit")
    assert get_active_direction(config)["id"] == second["id"]


def test_switch_after_three_days_without_submittable(config):
    direction = create_direction(config, region="USA", delay=1, universe="TOP3000", dataset_family="fundamental")
    activate_direction(config, direction["id"])
    active = get_active_direction(config)
    future = utc_now() + timedelta(days=4)
    result = evaluate_switch(config, active, now=future)
    assert result["should_switch"] is True
    assert result["reason"] == "no_submittable_3d"


def test_no_switch_when_recently_submittable(config):
    direction = create_direction(config, region="USA", delay=1, universe="TOP3000", dataset_family="fundamental")
    activate_direction(config, direction["id"])
    record_submittable(config, direction["id"])
    active = get_active_direction(config)
    result = evaluate_switch(config, active, now=utc_now() + timedelta(days=2))
    assert result["should_switch"] is False
