

def test_power_pool_shape_enforces_field_and_operator_limits():
    from wq_factory.research.themes import power_pool_shape

    operators = {"rank", "ts_delta", "ts_mean", "group_rank", "group_neutralize", "subtract", "add", "divide"}

    ok, reason = power_pool_shape("group_rank(ts_delta(close, 5), sector)", operators)
    assert ok and reason == ""

    four_fields = "add(add(rank(close), rank(volume)), add(rank(vwap), rank(cap)))"
    ok, reason = power_pool_shape(four_fields, operators)
    assert not ok and "unique fields" in reason

    names = ["op1", "op2", "op3", "op4", "op5", "op6", "op7", "op8", "op9"]
    nested = "close"
    for name in names:
        nested = f"{name}({nested})"
    ok, reason = power_pool_shape(nested, set(names))
    assert not ok and "operators" in reason


def test_asi_power_pool_theme_is_active_and_lists_workshop_datasets(config):
    import shutil
    from pathlib import Path

    from wq_factory.research.themes import active_themes, active_theme_datasets

    # The test config has a temporary root; copy the repository calendar in.
    repo_themes = Path(__file__).resolve().parents[2] / "config" / "themes.yaml"
    target = config.root / "config" / "themes.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(repo_themes, target)

    themes = active_themes(config, region="ASI", delay=1, on="2026-11-25")
    ids = {theme["id"] for theme in themes}
    assert "ASI_D1_PP_NOV26" in ids
    datasets = active_theme_datasets(config, region="ASI", delay=1)
    assert {"fundamental23", "fundamental17", "analyst69", "model26", "model138"} <= datasets
