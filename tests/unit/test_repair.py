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
    # rank() is bounded [0,1]; 1 - rank is the exact reverse, not -rank.
    assert candidates[0]["expression"] == "1 - (rank(ts_delta(close, 5)))"
    assert candidates[0]["region"] == "GLB"
    # A second pass must not keep spawning children for the same alpha.
    assert run_signflip(config, limit=5) == 0


def _passing_alpha(config, expression, tier="B"):
    alpha = create_alpha(config, expression, SETTINGS, status="EVALUATED")
    save_evaluation(
        config,
        {
            "id": f"EV-{alpha['id']}",
            "alpha_id": alpha["id"],
            "hard_gate": "PASS",
            "tier": tier,
            "sharpe": 1.7,
            "fitness": 0.9,
            "returns": 0.1,
            "turnover": 0.2,
            "reason": "platform checks pass",
        },
    )
    return alpha


def test_champion_mutation_varies_settings_only(config):
    from wq_factory.research.repair import run_champion_mutation

    alpha = _passing_alpha(config, "group_rank(ts_delta(close, 5), sector)")
    added = run_champion_mutation(config, limit=2)
    assert added > 0
    champions = [
        item
        for item in list_candidates(config)
        if item["source"] == f"champion:{alpha['id']}"
    ]
    assert champions
    assert all(item["expression"] == alpha["expression"] for item in champions)
    settings = {item["settings_json"] for item in champions}
    assert len(settings) == len(champions)
    # Children cap prevents the same champion from being re-mutated forever.
    assert run_champion_mutation(config, limit=2) == 0


def test_champion_mutation_skips_rejected_alphas(config):
    from wq_factory.research.repair import run_champion_mutation

    _alpha(
        config,
        "rank(ts_delta(close, 5))",
        sharpe=0.4,
        fitness=0.2,
        reason="IS prefilter: LOW_SHARPE",
    )
    assert run_champion_mutation(config, limit=2) == 0


def test_flip_expression_uses_one_minus_for_bounded_ranks():
    from wq_factory.research.repair import _flip_expression

    assert _flip_expression("rank(ts_delta(close, 5))") == "1 - (rank(ts_delta(close, 5)))"
    assert (
        _flip_expression("group_rank(ts_zscore(close, 20), country)")
        == "1 - (group_rank(ts_zscore(close, 20), country))"
    )
    # Zero-centred signals flip with a plain minus.
    assert _flip_expression("ts_zscore(close, 20)") == "-(ts_zscore(close, 20))"
