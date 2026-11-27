"""GLB/D1 Cluster Alpha template tests."""

from __future__ import annotations

from wq_factory.research.cluster import build_cluster_items

KNOWN = {
    "rank",
    "group_mean",
    "group_normalize",
    "group_count",
    "ts_delta",
    "ts_zscore",
    "ts_mean",
    "ts_std_dev",
    "trade_when",
}


def _items(limit: int = 12):
    return build_cluster_items(
        fields=[
            {"id": "cluster_signal", "coverage": 0.9, "alpha_count": 10},
            {"id": "other_signal", "coverage": 0.8, "alpha_count": 20},
        ],
        settings={"region": "GLB", "delay": 1, "universe": "TOP3000", "neutralization": "MARKET"},
        dataset_id="stock_cluster_dl",
        region="GLB",
        known_operators=KNOWN,
        operator_specs={},
        limit=limit,
    )


def test_cluster_templates_are_industry_aggregated_and_compact():
    items = _items()
    assert items
    expressions = " ".join(item["expression"] for item in items)
    assert "group_mean" in expressions
    assert "rank(" in expressions
    # Within-industry selection and industry neutralization are anti-cluster.
    assert "group_rank" not in expressions
    assert "group_zscore" not in expressions
    for item in items:
        assert item["operators"] <= 8
        assert item["fields"] <= 3
        assert item["generator"].startswith("cluster_")


def test_cluster_templates_are_glb_only():
    assert (
        build_cluster_items(
            fields=[{"id": "f", "coverage": 0.9}],
            settings={"region": "ASI"},
            dataset_id="analyst69",
            region="ASI",
            known_operators=KNOWN,
            operator_specs={},
        )
        == []
    )
