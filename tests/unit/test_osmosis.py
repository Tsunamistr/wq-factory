"""Osmosis allocation rules and planner (pure logic, no network)."""

from wq_factory.policies import osmosis


def _alpha(alpha_id, region="USA", delay=1, sharpe=2.0, turnover=0.10,
           kind="REGULAR", power_pool=True, expr="liabilities/assets"):
    classifications = (
        [{"id": "POWER_POOL:POWER_POOL_ELIGIBLE"}] if power_pool else [{"id": "REGULAR:REGULAR"}]
    )
    return {
        "id": alpha_id,
        "type": kind,
        "stage": "OS",
        "status": "ACTIVE",
        "settings": {"region": region, "delay": delay, "universe": "TOP3000"},
        "classifications": classifications,
        "regular": {"code": expr},
        "is": {"sharpe": sharpe, "turnover": turnover, "fitness": sharpe},
    }


def test_allocate_points_hits_the_target_exactly():
    points = osmosis.allocate_points([3.0] + [1.0] * 9)
    assert sum(points) == osmosis.SCOPE_POINTS
    assert len(points) == 10


def test_allocate_points_respects_cap_and_floor():
    points = osmosis.allocate_points([100.0] + [1.0] * 14, cap=0.12, floor=0.035)
    assert sum(points) == osmosis.SCOPE_POINTS
    assert max(points) <= 12_000
    assert min(points) >= 3_500


def test_allocate_points_keeps_wide_pools_feasible():
    # A floor of 3.5% is impossible with 40 alphas; it has to shrink.
    points = osmosis.allocate_points([1.0] * 40, cap=0.12, floor=0.035)
    assert sum(points) == osmosis.SCOPE_POINTS
    assert all(p > 0 for p in points)


def test_validate_plan_catches_every_rule():
    bad = {
        "USA_D1": {f"u{i}": 10_000 for i in range(9)},
        "EUR_D1": {f"e{i}": 9_000 for i in range(10)},
    }
    problems = " ".join(osmosis.validate_plan(bad))
    assert "at least 3" in problems
    assert "USA_D1: 9 alphas" in problems
    assert "EUR_D1: 90000 points" in problems


def test_validate_plan_accepts_a_compliant_plan():
    plan = {
        "USA_D1": {f"u{i}": 10_000 for i in range(10)},
        "EUR_D1": {f"e{i}": 10_000 for i in range(10)},
        "ASI_D1": {f"a{i}": 10_000 for i in range(10)},
    }
    assert osmosis.validate_plan(plan) == []


def test_score_prefers_out_of_sample_evidence():
    alpha = _alpha("A", sharpe=3.0)
    assert osmosis.score_alpha(alpha, {"sharpe": 1.2}) == 1.2
    # Without OS data the IS Sharpe is shrunk hard.
    assert osmosis.score_alpha(alpha, None) < 1.2


def test_score_punishes_expensive_and_untested_alphas():
    cheap = osmosis.score_alpha(_alpha("A", turnover=0.05), {"sharpe": 1.5})
    pricey = osmosis.score_alpha(_alpha("B", turnover=0.60), {"sharpe": 1.5})
    assert pricey < cheap - 1.0


def test_eligibility_matches_the_platform_rule():
    assert osmosis.is_eligible(_alpha("A"))
    assert osmosis.is_eligible(_alpha("B", kind="SUPER", power_pool=False))
    assert not osmosis.is_eligible(_alpha("C", power_pool=False))


def test_plan_keeps_a_valid_scope_untouched(config):
    alphas = [_alpha(f"u{i}") for i in range(12)]
    scores = {a["id"]: 1.5 for a in alphas}
    current = {"USA_D1": {a["id"]: 10_000 for a in alphas[:10]}}
    plan, _notes = osmosis.plan_scopes(config, alphas, scores, current)
    assert plan["USA_D1"] == current["USA_D1"]


def test_plan_repairs_a_scope_that_lost_an_alpha(config):
    alphas = [_alpha(f"u{i}") for i in range(14)]
    scores = {a["id"]: 1.5 for a in alphas}
    # Only nine saved alphas: the scope is invalid and has to be rebuilt.
    broken = {a["id"]: 10_000 for a in alphas[:9]}
    plan, notes = osmosis.plan_scopes(config, alphas, scores, {"USA_D1": broken})
    members = plan["USA_D1"]
    assert sum(members.values()) == osmosis.SCOPE_POINTS
    assert len(members) >= osmosis.MIN_ALPHAS
    assert notes


def test_plan_skips_scopes_below_the_minimum_and_never_picks_ineligible(config):
    alphas = [_alpha(f"u{i}") for i in range(12)]
    alphas += [_alpha(f"x{i}", power_pool=False) for i in range(5)]
    scores = {a["id"]: 1.5 for a in alphas}
    scores.update({f"x{i}": 9.0 for i in range(5)})
    plan, _notes = osmosis.plan_scopes(config, alphas, scores, {})
    picked = set(plan.get("USA_D1", {}))
    assert picked
    assert not any(pid.startswith("x") for pid in picked)


def test_plan_keeps_parked_alphas_at_one_point(config):
    alphas = [_alpha(f"u{i}") for i in range(12)]
    scores = {a["id"]: 1.5 for a in alphas}
    # One allocated alpha has fallen apart: it must stay at 1 point so the
    # scope total and the >=10 rule still hold.
    scores["u0"] = -3.0
    current = {"USA_D1": {a["id"]: 10_000 for a in alphas[:10]}}
    current["USA_D1"]["u0"] = 10_000
    plan, _notes = osmosis.plan_scopes(config, alphas, scores, current)
    assert plan["USA_D1"]["u0"] == 1
    assert sum(plan["USA_D1"].values()) == osmosis.SCOPE_POINTS


def test_diff_plan_only_reports_real_changes():
    current = {"USA_D1": {"a": 10_000, "b": 90_000}}
    plan = {"USA_D1": {"a": 10_000, "b": 50_000, "c": 40_000}}
    steps = osmosis.diff_plan(plan, current)
    assert ("USA_D1", "a", 10_000, 10_000) not in steps
    assert ("USA_D1", "b", 90_000, 50_000) in steps
    assert ("USA_D1", "c", 0, 40_000) in steps
