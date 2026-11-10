"""Tests for transient-failure candidate requeue."""

from __future__ import annotations

from wq_factory.db.candidates import add_candidates, requeue_by_alpha
from wq_factory.db.connection import connection


def _candidate(config):
    add_candidates(
        config,
        [
            {
                "expression": "ts_zscore(field_a, 20)",
                "settings": {"region": "USA", "delay": 1, "universe": "TOP3000"},
                "hypothesis": "test",
            }
        ],
        source="generator",
        dataset_id="ds",
    )
    with connection(config) as conn:
        row = conn.execute("SELECT id, priority FROM expression_candidates").fetchone()
        conn.execute(
            "UPDATE expression_candidates SET alpha_id = ?, priority = ? WHERE id = ?",
            ("A1", 50, row["id"]),
        )
    return row["id"]


def test_requeue_transient_failure(config):
    candidate_id = _candidate(config)
    first = requeue_by_alpha(
        config, ["A1"], reason="429", max_retries=2, priority_penalty=20
    )
    assert first["requeued"] == 1
    with connection(config) as conn:
        row = conn.execute(
            "SELECT status, retry_count, alpha_id, priority FROM expression_candidates WHERE id = ?",
            (candidate_id,),
        ).fetchone()
    assert row["status"] == "NEW"
    assert row["retry_count"] == 1
    assert row["alpha_id"] is None
    assert row["priority"] == 70

    second = requeue_by_alpha(
        config, ["A1"], reason="429", max_retries=2, priority_penalty=20
    )
    assert second["requeued"] == 0
    with connection(config) as conn:
        conn.execute(
            "UPDATE expression_candidates SET alpha_id = ? WHERE id = ?",
            ("A2", candidate_id),
        )
    second = requeue_by_alpha(
        config, ["A2"], reason="429", max_retries=2, priority_penalty=20
    )
    assert second["requeued"] == 1
    with connection(config) as conn:
        conn.execute(
            "UPDATE expression_candidates SET alpha_id = ? WHERE id = ?",
            ("A3", candidate_id),
        )
    third = requeue_by_alpha(
        config, ["A3"], reason="429", max_retries=2, priority_penalty=20
    )
    assert third["dead"] == 1
    with connection(config) as conn:
        row = conn.execute(
            "SELECT status FROM expression_candidates WHERE id = ?", (candidate_id,)
        ).fetchone()
    assert row["status"] == "DEAD"
