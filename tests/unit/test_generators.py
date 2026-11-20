"""Tests for the deterministic research generator library."""

from __future__ import annotations

from wq_factory.expressions.lint import lint_expression
from wq_factory.research.generators import (
    BASIC_OPS,
    DEFAULT_GENERATORS,
    GENERATOR_NAMES,
    TS_OPS,
    generate,
    list_generators,
)

KNOWN_OPERATORS = set(BASIC_OPS) | set(TS_OPS) | {
    "abs",
    "add",
    "bucket",
    "dense",
    "densify",
    "divide",
    "group_cartesian_product",
    "group_max",
    "group_mean",
    "group_min",
    "group_neutralize",
    "group_normalize",
    "group_rank",
    "group_scale",
    "group_zscore",
    "rank",
    "subtract",
    "trade_when",
    "ts_backfill",
    "ts_corr",
    "ts_covariance",
    "ts_regression",
    "ts_step",
    "vec_avg",
    "vec_sum",
    "vector_neut",
}


def _fields() -> list[dict[str, object]]:
    return [
        {"id": "anl4_eps_1qf", "score": 0.95, "type": "MATRIX"},
        {"id": "anl4_rev_1qf", "score": 0.85, "type": "MATRIX"},
        {"id": "anl4_cov_1qf", "score": 0.75, "type": "MATRIX"},
    ]


def _generate(**overrides):
    params = {
        "fields": _fields(),
        "known_operators": KNOWN_OPERATORS,
        "settings": {"region": "USA", "universe": "TOP3000", "delay": 1},
        "region": "USA",
        "dataset_id": "analyst4",
        "limit": 8,
        "per_field": 10,
        "per_family": 10,
        "per_pattern": 10,
        "per_generator": 10,
        "max_operators": 8,
        "max_fields": 3,
    }
    params.update(overrides)
    return generate(**params)


def test_catalog_has_expected_generators():
    catalog = {item["name"] for item in list_generators()}
    assert set(GENERATOR_NAMES) == catalog
    assert "first_order" in DEFAULT_GENERATORS
    assert "group" in DEFAULT_GENERATORS
    assert "trade_when" in DEFAULT_GENERATORS
    assert "group_compare" in DEFAULT_GENERATORS
    assert "vector" not in DEFAULT_GENERATORS


def test_order_ladder_defaults_to_first_order_probe():
    items = _generate(generators=["order_ladder"], limit=40, windows=(22, 66))
    patterns = {str(item["pattern"]) for item in items}
    assert patterns
    assert all(pattern.startswith("order1_") for pattern in patterns)
    for item in items:
        assert lint_expression(item["expression"]).ok


def test_order_ladder_can_expand_to_three_orders():
    items = _generate(
        generators=["order_ladder"], limit=40, windows=(22, 66), max_ladder_order=3
    )
    patterns = {str(item["pattern"]) for item in items}
    assert any(pattern.startswith("order1_ts") for pattern in patterns)
    assert any(pattern.startswith("order2_") for pattern in patterns)
    assert any(pattern.startswith("order3_") for pattern in patterns)


def test_first_order_is_deterministic_and_valid():
    first = _generate(generators=["first_order"], windows=(20, 60))
    second = _generate(generators=["first_order"], windows=(20, 60))
    assert [item["expression"] for item in first] == [
        item["expression"] for item in second
    ]
    assert first
    for item in first:
        assert lint_expression(item["expression"]).ok
        assert item["generator"] == "first_order"
        assert item["hypothesis"].startswith("generator=first_order")


def test_first_order_respects_limit_and_field_cap():
    items = _generate(generators=["first_order"], limit=5, per_field=2)
    assert len(items) <= 5
    counts: dict[str, int] = {}
    for item in items:
        field_id = item["field_id"] or ""
        counts[field_id] = counts.get(field_id, 0) + 1
    assert all(count <= 2 for count in counts.values())


def test_group_uses_research_seed():
    seed = "ts_zscore(anl4_eps_1qf, 22)"
    items = _generate(
        generators=["group"],
        seed_expressions=[seed],
        fields=[],
        limit=4,
    )
    assert items
    assert all(seed in item["expression"] for item in items)
    assert all(item["generator"] == "group" for item in items)
    assert all(lint_expression(item["expression"]).ok for item in items)


def test_trade_when_uses_research_seed():
    seed = "ts_delta(anl4_eps_1qf, 22)"
    items = _generate(
        generators=["trade_when"],
        seed_expressions=[seed],
        fields=[],
        limit=4,
    )
    assert items
    assert all(seed in item["expression"] for item in items)
    assert all(item["expression"].startswith("trade_when(") for item in items)


def test_group_compare_is_single_line_and_valid():
    items = _generate(generators=["group_compare"], limit=4)
    assert items
    for item in items:
        assert ";" not in item["expression"]
        assert "group_cartesian_product" in item["expression"]
        assert lint_expression(item["expression"]).ok


def test_pair_generator_uses_two_fields():
    items = _generate(generators=["pair"], limit=6)
    assert items
    assert any(item["pattern"].startswith("pair") for item in items)
    assert all(lint_expression(item["expression"]).ok for item in items)


def test_extended_groups_adds_region_pool():
    common = _generate(
        generators=["group"],
        seed_expressions=["ts_zscore(anl4_eps_1qf, 22)"],
        fields=[],
        extended_groups=False,
        limit=20,
    )
    extended = _generate(
        generators=["group"],
        seed_expressions=["ts_zscore(anl4_eps_1qf, 22)"],
        fields=[],
        extended_groups=True,
        region="USA",
        limit=20,
    )
    assert len(extended) >= len(common)
    assert any("pv13_" in item["expression"] or "sta1_" in item["expression"] for item in extended)
    assert not any("pv13_" in item["expression"] for item in common)


def test_invalid_seed_is_ignored():
    items = _generate(
        generators=["group"],
        seed_expressions=["ts_zscore(unbalanced"],
        fields=[],
        limit=4,
    )
    assert items == []


def test_history_family_is_penalized():
    baseline = _generate(
        generators=["first_order"],
        limit=100,
        per_pattern=20,
        per_family=50,
        per_field=50,
    )
    target = baseline[0]
    history = [{"expression": target["expression"], "family": target["family"]}]
    penalized = _generate(
        generators=["first_order"],
        limit=100,
        per_pattern=20,
        per_family=50,
        per_field=50,
        history=history,
    )
    match = next(
        item for item in penalized if item["expression"] == target["expression"]
    )
    assert match["score"] < target["score"]


def test_bulk_generation_returns_hundreds():
    fields = [
        {"id": f"f{index}", "score": 1.0 - index * 0.001, "type": "MATRIX"}
        for index in range(60)
    ]
    items = generate(
        fields=fields,
        known_operators=KNOWN_OPERATORS,
        settings={"region": "USA", "universe": "TOP3000", "delay": 1},
        region="USA",
        dataset_id="analyst4",
        generators=["first_order"],
        limit=300,
    )
    assert len(items) == 300
    assert len({item["expression"] for item in items}) == 300


def test_zero_field_items_pair_main_with_unused_field():
    from wq_factory.research.zero_fields import build_zero_field_items

    items = build_zero_field_items(
        main_fields=[{"id": "mdl_main_field", "user_count": 120}],
        zero_fields=[{"id": "mdl_zero_field", "user_count": 0}],
        settings={"region": "GLB", "delay": 1, "universe": "TOP3000"},
        dataset_id="model140",
        region="GLB",
        known_operators={
            "trade_when",
            "rank",
            "ts_zscore",
            "ts_regression",
            "min",
            "ts_mean",
            "vector_neut",
        },
        operator_specs=None,
        limit=4,
    )
    assert items
    assert all("mdl_zero_field" in item["expression"] for item in items)
    assert all(item["zero_fields"] == 1 for item in items)
    assert all(item["dataset_id"] == "model140" for item in items)
    assert all("zero_field=mdl_zero_field" in item["hypothesis"] for item in items)
