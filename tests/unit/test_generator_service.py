"""Tests for the generator write path (paused/buffer/idempotency)."""

from __future__ import annotations

from wq_factory.db.connection import connection
from wq_factory.research import generator_service
from wq_factory.research.generators import BASIC_OPS, TS_OPS

KNOWN_OPERATORS = set(BASIC_OPS) | set(TS_OPS) | {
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
    "vector_neut",
}


def _fake_inputs(config, **kwargs):
    return {
        "fields": [{"id": "f1", "score": 1.0, "type": "MATRIX"}],
        "focus_fields": [],
        "known_operators": KNOWN_OPERATORS,
        "operator_specs": {},
        "history": [],
        "feedback": {"failure_counts": {}, "suggestions": []},
        "direction": {"id": "D-TEST", "thesis": "test thesis"},
        "settings": {
            "region": "USA",
            "delay": 1,
            "universe": "TOP3000",
            "neutralization": "NONE",
            "decay": 0,
            "truncation": 0.08,
        },
        "neutralization": "NONE",
    }


def test_paused_blocks_enqueue(config, monkeypatch):
    monkeypatch.setattr(generator_service, "build_generation_inputs", _fake_inputs)
    (config.data_dir / "PAUSED").write_text("1", encoding="utf-8")
    result = generator_service.generate_for_dataset(
        config, dataset_id="ds", generators=["first_order"], limit=3
    )
    assert result["skipped"] == "paused"
    assert result["added"] == 0


def test_buffer_full_blocks_enqueue(config, monkeypatch):
    monkeypatch.setattr(generator_service, "build_generation_inputs", _fake_inputs)
    monkeypatch.setattr(generator_service, "count_new", lambda cfg: 9999)
    result = generator_service.generate_for_dataset(
        config, dataset_id="ds", generators=["first_order"], limit=3
    )
    assert result["skipped"] == "candidate_buffer_full"
    assert result["added"] == 0


def test_dry_run_does_not_write(config, monkeypatch):
    monkeypatch.setattr(generator_service, "build_generation_inputs", _fake_inputs)
    result = generator_service.generate_for_dataset(
        config, dataset_id="ds", generators=["first_order"], limit=3, dry_run=True
    )
    assert result["generated"] > 0
    assert result["added"] == 0
    with connection(config) as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM expression_candidates").fetchone()["n"]
    assert count == 0


def test_enqueue_is_idempotent_and_audited(config, monkeypatch):
    monkeypatch.setattr(generator_service, "build_generation_inputs", _fake_inputs)
    first = generator_service.generate_for_dataset(
        config, dataset_id="ds", generators=["first_order"], limit=3
    )
    second = generator_service.generate_for_dataset(
        config, dataset_id="ds", generators=["first_order"], limit=3
    )
    assert first["added"] > 0
    # A later call may surface deeper pool items that were never tried, but it
    # must never re-add an expression/settings pair that already exists.
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT source, dataset_id, hypothesis, expression_hash FROM expression_candidates"
        ).fetchall()
    assert rows
    assert len({row["expression_hash"] for row in rows}) == len(rows)
    assert all(row["source"] == "generator" for row in rows)
    assert all(row["dataset_id"] == "ds" for row in rows)
    assert all("generator=" in row["hypothesis"] for row in rows)
