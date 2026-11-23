from wq_factory.db.alphas import create_alpha, mark_simulated, set_alpha_status
from wq_factory.db.candidates import add_candidates, link_candidate_alpha
from wq_factory.db.checks import save_evaluation
from wq_factory.db.connection import connection
from wq_factory.policies import budget, submission


def test_budget_tracks_simulations(config):
    assert budget.simulation_count_today(config) == 0
    budget.record_simulation(config, 8, direction_id="D1", is_exploration=True)
    assert budget.simulation_count_today(config) == 8
    assert budget.exploration_count_today(config) == 8
    assert budget.can_run(config, 1)


def test_budget_limit(config):
    config.data.setdefault("research", {})["daily_simulation_budget"] = 10
    budget.record_simulation(config, 10)
    assert not budget.can_run(config, 1)


def _candidate(config, tier="A", quality=1.0):
    expression = f"rank(close) + {quality}"
    settings = {"region": "USA", "delay": 1}
    add_candidates(config, [{"expression": expression, "settings": settings}])
    with connection(config) as conn:
        row = conn.execute(
            "SELECT id FROM expression_candidates WHERE expression = ? ORDER BY created_at DESC LIMIT 1",
            (expression,),
        ).fetchone()
    candidate_id = row["id"]
    alpha = create_alpha(config, expression, settings)
    link_candidate_alpha(config, candidate_id, alpha["id"])
    mark_simulated(config, alpha["id"], "P1", {"id": "P1"})
    save_evaluation(
        config,
        {
            "id": f"EV-{tier}",
            "alpha_id": alpha["id"],
            "hard_gate": "PASS",
            "tier": tier,
            "quality_score": quality,
            "sharpe": 2.0,
            "fitness": 1.2,
            "returns": 0.1,
            "turnover": 0.2,
            "drawdown": 0.1,
            "margin": 0.0005,
            "checks_summary": {},
        },
    )
    set_alpha_status(config, alpha["id"], "EVALUATED", tier=tier)
    return alpha


def test_select_candidates_prefers_tier_a(config):
    _candidate(config, tier="B", quality=1.0)
    _candidate(config, tier="A", quality=0.5)
    candidates = submission.select_candidates(config)
    assert candidates[0]["tier"] == "A"


def test_can_submit_respects_limits(config):
    config.data.setdefault("submission", {}).update({"auto_submit": True, "daily_max": 1, "tier_b_max_per_day": 1})
    assert submission.can_submit(config, "A")[0]
    # simulate one submitted record
    from wq_factory.db.connection import transaction
    from wq_factory.utils.time import utc_now_iso

    alpha = _candidate(config, tier="A")
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO submissions(id, alpha_id, platform_alpha_id, tier, status, submitted_at, created_at, updated_at)
            VALUES ('S1', ?, 'P1', 'A', 'SUBMITTED', ?, ?, ?)
            """,
            (alpha["id"], utc_now_iso(), utc_now_iso(), utc_now_iso()),
        )
    assert not submission.can_submit(config, "A")[0]


def test_pre_screen_rejects_do_not_burn_platform_attempts(config):
    from wq_factory.db.alphas import create_alpha
    from wq_factory.db.connection import transaction
    from wq_factory.policies.submission import attempt_counts
    from wq_factory.utils.time import utc_now_iso

    alpha = create_alpha(config, "rank(close)", {"region": "USA", "delay": 1})
    now = utc_now_iso()
    with transaction(config) as conn:
        for index in range(5):
            conn.execute(
                "INSERT INTO submissions(id, alpha_id, platform_alpha_id, tier, status, "
                "reject_reason, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    f"SUB-T-{index}",
                    alpha["id"],
                    "P1",
                    "A",
                    "REJECTED",
                    "pre-screen blocked: LOW_2Y_SHARPE=1.0",
                    now,
                    now,
                ),
            )
        conn.execute(
            "INSERT INTO submissions(id, alpha_id, platform_alpha_id, tier, status, "
            "submitted_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("SUB-T-PLAT", alpha["id"], "P1", "A", "REJECTED", now, now, now),
        )
    # Five local pre-screen rejects are free; only the platform rejection counts.
    assert attempt_counts(config) == 1
