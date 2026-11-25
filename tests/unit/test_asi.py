"""ASI/D1 Power Pool template and field-filter tests."""

from __future__ import annotations

from wq_factory.research.asi import build_asi_items
from wq_factory.research.fields import signal_fields

KNOWN = {
    "group_rank",
    "group_zscore",
    "group_neutralize",
    "ts_delta",
    "ts_zscore",
    "ts_rank",
    "ts_backfill",
    "ts_covariance",
    "winsorize",
    "reverse",
    "vec_avg",
    "densify",
    "group_cartesian_product",
}


def _fields() -> list[dict]:
    return [
        {"id": "ebit", "type": "MATRIX", "coverage": 0.98, "alpha_count": 10},
        {"id": "assets", "type": "MATRIX", "coverage": 0.97, "alpha_count": 12},
        {"id": "mdl138_pdi", "type": "VECTOR", "coverage": 0.87, "alpha_count": 5},
    ]


def test_asi_templates_are_compact_and_use_country():
    items = build_asi_items(
        fields=_fields(),
        settings={"region": "ASI", "delay": 1, "universe": "MINVOL1M"},
        dataset_id="fundamental23",
        region="ASI",
        known_operators=KNOWN,
        operator_specs={},
        limit=8,
    )
    assert items
    for item in items:
        assert item["operators"] <= 8
        assert item["fields"] <= 3
        assert item["generator"].startswith("asi_")
    expressions = " ".join(item["expression"] for item in items)
    assert "country" in expressions
    assert "group_rank" in expressions  # T1 / T3
    assert "group_cartesian_product" in expressions  # T5


def test_short_interest_variance_template_is_gated_to_loan_fields():
    items = build_asi_items(
        fields=[
            {"id": "min_loan_rate_p5_twn", "type": "MATRIX", "coverage": 0.8},
        ],
        settings={"region": "ASI", "delay": 1},
        dataset_id="shortinterest3",
        region="ASI",
        known_operators=KNOWN,
        operator_specs={},
        limit=8,
    )
    assert any("ts_covariance" in item["expression"] for item in items)


def test_vector_fields_are_wrapped_with_vec_avg():
    items = build_asi_items(
        fields=[{"id": "mdl138_pdi", "type": "VECTOR", "coverage": 0.87}],
        settings={"region": "ASI", "delay": 1},
        dataset_id="model138",
        region="ASI",
        known_operators=KNOWN,
        operator_specs={},
        limit=4,
    )
    assert items
    assert any("vec_avg(mdl138_pdi)" in item["expression"] for item in items)


def test_metadata_fields_are_not_signal_fields():
    fields = [
        {"id": "annual_reporting_currency_code"},
        {"id": "annual_fiscal_month_number"},
        {"id": "net_income"},
        {"id": "assets"},
    ]
    kept = {field["id"] for field in signal_fields(fields)}
    assert kept == {"net_income", "assets"}
