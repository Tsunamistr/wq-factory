from wq_factory.evaluation.scoring import score_alpha
from wq_factory.evaluation.tiers import classify


def _check(name, result):
    return {"name": name, "result": result, "source": "platform_check"}


def _metrics(sharpe=1.8, fitness=0.9, turnover=0.2):
    return {"sharpe": sharpe, "fitness": fitness, "turnover": turnover, "returns": 0.08, "drawdown": 0.1, "margin": 0.0005}


def test_tier_a_when_all_pass_and_quality_met(config):
    checks = [_check("LOW_SHARPE", "PASS"), _check("SELF_CORRELATION", "PASS")]
    correlations = {"self": {"max": 0.2}, "prod": {"max": 0.3}}
    tier, reasons = classify(config, checks, correlations, 1.0, _metrics())
    assert tier == "A"
    assert reasons


def test_tier_b_when_checks_pass_but_quality_low(config):
    checks = [_check("LOW_SHARPE", "PASS")]
    correlations = {"self": {"max": 0.2}, "prod": {"max": 0.3}}
    tier, _ = classify(config, checks, correlations, 0.2, _metrics(sharpe=1.26, fitness=0.56))
    assert tier == "B"


def test_tier_c_on_hard_fail(config):
    checks = [_check("LOW_SHARPE", "FAIL")]
    correlations = {"self": {"max": 0.2}, "prod": {"max": 0.3}}
    tier, _ = classify(config, checks, correlations, 1.0, _metrics())
    assert tier == "C"


def test_pending_correlation_resolved_by_local_data(config):
    checks = [_check("SELF_CORRELATION", "PENDING"), _check("PROD_CORRELATION", "PENDING")]
    correlations = {"self": {"max": 0.1}, "prod": {"max": 0.2}}
    tier, _ = classify(config, checks, correlations, 1.0, _metrics())
    assert tier == "A"


def test_pending_non_correlation_stays_pending(config):
    checks = [_check("DATA_DIVERSITY", "PENDING")]
    correlations = {"self": {"max": 0.1}, "prod": {"max": 0.2}}
    tier, reasons = classify(config, checks, correlations, 1.0, _metrics())
    assert tier == "PENDING"
    assert "DATA_DIVERSITY" in reasons[0]


def test_high_correlation_is_tier_c(config):
    checks = []
    correlations = {"self": {"max": 0.8}, "prod": {"max": 0.2}}
    tier, _ = classify(config, checks, correlations, 1.0, _metrics())
    assert tier == "C"


def test_power_pool_ignores_regular_correlation_gate(config):
    checks = [_check("PROD_CORRELATION", "PASS"), _check("LOW_FITNESS", "WARNING")]
    correlations = {"self": {"max": 0.2}, "prod": {"max": 0.72}}
    tier, reasons = classify(
        config, checks, correlations, 0.4, _metrics(sharpe=1.98, fitness=0.42), pool="POWER_POOL"
    )
    assert tier == "B"
    assert not any("PROD_CORRELATION" in reason for reason in reasons)


def test_score_rewards_better_metrics(config):
    low = score_alpha(config, _metrics(sharpe=0.5, fitness=0.2))
    high = score_alpha(config, _metrics(sharpe=2.0, fitness=1.2))
    assert high > low


def test_ignore_pending_submission_checks_before_submit(config):
    checks = [
        _check("LOW_SHARPE", "PASS"),
        _check("SELF_CORRELATION", "PENDING"),
        _check("PROD_CORRELATION", "PENDING"),
        _check("DATA_DIVERSITY", "PENDING"),
        _check("POWER_POOL_CORRELATION", "PENDING"),
    ]
    correlations = {"self": {"max": 0.2}}
    tier, reasons = classify(
        config,
        checks,
        correlations,
        1.0,
        _metrics(),
        ignore_pending={"PROD_CORRELATION", "DATA_DIVERSITY", "POWER_POOL_CORRELATION"},
    )
    assert tier == "A"
    assert reasons

    blocked, _ = classify(
        config,
        checks,
        {"self": {"max": 0.2}, "prod": {"max": 0.2}},
        1.0,
        _metrics(),
        ignore_pending={"DATA_DIVERSITY", "POWER_POOL_CORRELATION"},
    )
    assert blocked == "A"


def test_pending_checks_still_block_without_ignore_list(config):
    checks = [_check("LOW_SHARPE", "PASS"), _check("DATA_DIVERSITY", "PENDING")]
    tier, _ = classify(config, checks, {"self": {"max": 0.1}}, 1.0, _metrics())
    assert tier == "PENDING"
