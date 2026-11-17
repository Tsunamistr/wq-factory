from wq_factory.db.alphas import create_alpha
from wq_factory.db.candidates import list_candidates
from wq_factory.db.checks import save_evaluation
from wq_factory.research.repair import find_signflips, run_signflip

SETTINGS = {
    "region": "GLB",
    "universe": "TOP3000",
    "delay": 1,
    "decay": 0,
    "neutralization": "INDUSTRY",
    "truncation": 0.08,
    "language": "FASTEXPR",
}


def _alpha(config, expression, *, sharpe, fitness, reason, turnover=0.1):
    alpha = create_alpha(config, expression, SETTINGS, status="SIMULATED")
    save_evaluation(
        config,
        {
            "id": f"EV-{alpha['id']}",
            "alpha_id": alpha["id"],
            "hard_gate": "FAIL",
            "tier": "C",
            "sharpe": sharpe,
            "fitness": fitness,
            "returns": -0.2,
            "turnover": turnover,
            "reason": reason,
        },
    )
    return alpha


def test_find_signflips_selects_strong_negative_alphas(config):
    _alpha(
        config,
        "rank(ts_delta(close, 5))",
        sharpe=-3.2,
        fitness=-1.4,
        reason="IS prefilter: LOW_SHARPE, LOW_FITNESS",
    )
    _alpha(
        config,
        "rank(ts_delta(volume, 5))",
        sharpe=-0.4,
        fitness=-0.2,
        reason="IS prefilter: LOW_SHARPE",
    )
    picked = find_signflips(config, limit=5)
    assert len(picked) == 1
    assert picked[0]["sharpe"] == -3.2


def test_signflip_skips_checks_a_negation_cannot_fix(config):
    _alpha(
        config,
        "rank(ts_delta(close, 5))",
        sharpe=-2.5,
        fitness=-1.1,
        reason="IS prefilter: LOW_SHARPE, CONCENTRATED_WEIGHT",
    )
    assert find_signflips(config, limit=5) == []


def test_run_signflip_negates_expression_and_keeps_region(config):
    _alpha(
        config,
        "rank(ts_delta(close, 5))",
        sharpe=-2.8,
        fitness=-1.2,
        reason="IS prefilter: LOW_SHARPE, LOW_FITNESS",
    )
    added = run_signflip(config, limit=5)
    assert added == 1
    candidates = [c for c in list_candidates(config) if c["source"].startswith("signflip:")]
    assert len(candidates) == 1
    assert candidates[0]["expression"] == "-(rank(ts_delta(close, 5)))"
    assert candidates[0]["region"] == "GLB"
    # A second pass must not keep spawning children for the same alpha.
    assert run_signflip(config, limit=5) == 0
