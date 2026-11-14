"""Tests for the read-only dashboard data layer."""

from __future__ import annotations

import sqlite3

import pytest

from wq_factory.dashboard import queries


def test_connect_ro_rejects_writes(tmp_path):
    db_path = tmp_path / "readonly.sqlite3"
    writable = sqlite3.connect(db_path)
    writable.execute("CREATE TABLE t (value INTEGER)")
    writable.execute("INSERT INTO t (value) VALUES (1)")
    writable.commit()
    writable.close()

    conn = queries.connect_ro(db_path)
    try:
        assert conn.execute("SELECT value FROM t").fetchone()["value"] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO t (value) VALUES (2)")
    finally:
        conn.close()


def test_cst_conversion():
    assert queries.cst("2026-11-07T09:30:00+00:00", "%Y-%m-%d %H:%M") == "2026-11-07 17:30"


def test_timeseries_has_24_buckets(config):
    conn = queries.connect_ro(config.db_path)
    try:
        payload = queries.timeseries(conn)
    finally:
        conn.close()
    assert len(payload["hours"]) == 24
    assert payload["totals"]["sim_ok"] == 0
    assert "candidates" in payload["hours"][0]


def test_pipeline_separates_historical_and_submittable_tiers(config):
    conn = queries.connect_ro(config.db_path)
    try:
        payload = queries.pipeline_counts(conn)
    finally:
        conn.close()
    assert payload["submittable"] == {"A": 0, "B": 0}
    assert "tiers" in payload


def test_submission_exposes_superalpha_section(config):
    conn = queries.connect_ro(config.db_path)
    try:
        payload = queries.submission(conn, config)
    finally:
        conn.close()
    assert payload["daily_max"] == 4
    superalpha = payload["superalpha"]
    assert superalpha["daily_max"] == 1
    assert superalpha["recent"] == []
    assert superalpha["active_count"] == 0


def test_alpha_panel_empty_database(config):
    conn = queries.connect_ro(config.db_path)
    try:
        payload = queries.alpha_panel(conn)
    finally:
        conn.close()
    assert payload["counts"]["eligible"] == 0
    assert payload["top"] == []
    assert payload["compliant"] == []
