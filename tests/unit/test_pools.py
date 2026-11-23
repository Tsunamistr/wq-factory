from wq_factory.evaluation.tiers import classify
from wq_factory.policies.pools import (
    POWER_POOL,
    description_template,
    exempted_checks,
    power_pool_eligibility,
)


def _details(description="Idea: test\nRationale for data used: test\nRationale for operators used: test " + "x" * 30):
    return {
        "regular": {
            "code": "rank(ts_zscore(field_a, 20))",
            "operatorCount": 3,
            "description": description,
        },
        "is": {
            "sharpe": 1.2,
            "riskNeutralized": {"sharpe": 1.1},
        },
    }


def _checks():
    return [
        {"name": "LOW_SUB_UNIVERSE_SHARPE", "result": "PASS"},
        {"name": "LOW_FITNESS", "result": "FAIL"},
        {"name": "PROD_CORRELATION", "result": "FAIL"},
    ]


def test_power_pool_eligible_with_template_description():
    eligible, reasons = power_pool_eligibility(
        alpha_details=_details(),
        is_metrics={"sharpe": 1.2, "turnover": 0.2, "riskNeutralized": {"sharpe": 1.1}},
        checks=_checks(),
        correlations={"self": {"max": 0.3}},
        expression="rank(ts_zscore(field_a, 20))",
        operator_names={"rank", "ts_zscore"},
    )
    assert eligible, reasons


def test_power_pool_ignores_regular_self_correlation():
    eligible, reasons = power_pool_eligibility(
        alpha_details=_details(),
        is_metrics={"sharpe": 1.2, "turnover": 0.2, "riskNeutralized": {"sharpe": 1.1}},
        checks=_checks(),
        correlations={"self": {"max": 0.9}},
        expression="rank(ts_zscore(field_a, 20))",
        operator_names={"rank", "ts_zscore"},
        power_pool_self_max=None,
    )
    assert eligible, reasons


def test_power_pool_eligible_without_description():
    details = _details(description="")
    eligible, reasons = power_pool_eligibility(
        alpha_details=details,
        is_metrics={"sharpe": 1.2, "turnover": 0.2, "riskNeutralized": {"sharpe": 1.1}},
        checks=_checks(),
        correlations={"self": {"max": 0.9}},
        expression="rank(ts_zscore(field_a, 20))",
        operator_names={"rank", "ts_zscore"},
    )
    assert eligible, reasons


def test_power_pool_rejects_high_turnover():
    eligible, reasons = power_pool_eligibility(
        alpha_details=_details(),
        is_metrics={"sharpe": 1.2, "turnover": 0.9, "riskNeutralized": {"sharpe": 1.1}},
        checks=_checks(),
        correlations={"self": {"max": 0.3}},
        expression="rank(ts_zscore(field_a, 20))",
        operator_names={"rank", "ts_zscore"},
    )
    assert not eligible
    assert any("turnover" in reason for reason in reasons)


def test_power_pool_tier_exempts_fitness_and_prod_corr(config):
    checks = [
        {"name": "LOW_SHARPE", "result": "FAIL", "value": 1.2},
        {"name": "LOW_FITNESS", "result": "FAIL", "value": 0.3},
        {"name": "PROD_CORRELATION", "result": "FAIL", "value": 0.9},
        {"name": "LOW_SUB_UNIVERSE_SHARPE", "result": "PASS"},
    ]
    tier, _ = classify(
        config,
        checks,
        {"self": {"max": 0.2}},
        0.3,
        {"sharpe": 1.2, "fitness": 0.3, "turnover": 0.2},
        exempt_checks=exempted_checks(POWER_POOL),
        pool=POWER_POOL,
    )
    assert tier in {"A", "B"}


def test_description_template_min_length():
    text = description_template(
        expression="rank(ts_zscore(field_a, 20))",
        evaluation={"reason": "test reason"},
        operator_names={"rank", "ts_zscore"},
    )
    assert len(text) >= 100
    assert "Idea:" in text
    assert "Rationale for data used:" in text
    assert "Rationale for operators used:" in text


def test_power_pool_description_requires_three_labelled_sections():
    from wq_factory.policies.pools import validate_power_pool_description

    body = "x" * 120
    ok = (
        f"Idea: {body}\n"
        f"Rationale for data used: {body}\n"
        f"Rationale for operators used: {body}"
    )
    assert validate_power_pool_description(ok) == []

    plain = f"Idea: {body}\nRationale: {body}"
    problems = validate_power_pool_description(plain)
    assert any("Rationale for data used" in item for item in problems)
    assert any("Rationale for operators used" in item for item in problems)


def test_unavailable_fields_flags_legacy_usa_fields_in_glb():
    from wq_factory.policies.pools import unavailable_fields

    ops = {"ts_zscore", "group_rank"}
    assert unavailable_fields("ts_zscore(assets / debt, 20)", "GLB", ops) == [
        "assets",
        "debt",
    ]
    # USA supports them, so nothing is blocked there.
    assert unavailable_fields("ts_zscore(assets / debt, 20)", "USA", ops) == []
    # Dataset fields and standard market fields are not touched.
    assert unavailable_fields("group_rank(cap, sector)", "GLB", ops) == []
