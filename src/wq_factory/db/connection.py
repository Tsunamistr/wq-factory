"""SQLite connection and initialization."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ..config import Config
from ..utils.time import utc_now_iso

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def connect(config: Config) -> sqlite3.Connection:
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        config.db_path,
        timeout=30.0,
        isolation_level=None,
        check_same_thread=False,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


@contextmanager
def connection(config: Config) -> Iterator[sqlite3.Connection]:
    conn = connect(config)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(config: Config) -> Iterator[sqlite3.Connection]:
    conn = connect(config)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _apply_light_migrations(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the first schema version."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(directions)").fetchall()}
    if "last_submittable_at" not in columns:
        conn.execute("ALTER TABLE directions ADD COLUMN last_submittable_at TEXT")

    alpha_columns = {row["name"] for row in conn.execute("PRAGMA table_info(alphas)").fetchall()}
    if "pool" not in alpha_columns:
        conn.execute("ALTER TABLE alphas ADD COLUMN pool TEXT")

    candidate_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(expression_candidates)").fetchall()
    }
    if "dataset_ids" not in candidate_columns:
        conn.execute("ALTER TABLE expression_candidates ADD COLUMN dataset_ids TEXT")
    if "retry_count" not in candidate_columns:
        conn.execute(
            "ALTER TABLE expression_candidates ADD COLUMN retry_count INTEGER DEFAULT 0"
        )

    super_columns = {row["name"] for row in conn.execute("PRAGMA table_info(superalphas)").fetchall()}
    if super_columns and "submitted_at" not in super_columns:
        conn.execute("ALTER TABLE superalphas ADD COLUMN submitted_at TEXT")

    variant_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(superalpha_variants)").fetchall()
    }
    for column in ("rationale", "expected", "source"):
        if variant_columns and column not in variant_columns:
            conn.execute(f"ALTER TABLE superalpha_variants ADD COLUMN {column} TEXT")

    evaluation_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(evaluations)").fetchall()
    }
    if evaluation_columns and "theme_json" not in evaluation_columns:
        conn.execute("ALTER TABLE evaluations ADD COLUMN theme_json TEXT")
    if evaluation_columns and "theme_multiplier" not in evaluation_columns:
        conn.execute("ALTER TABLE evaluations ADD COLUMN theme_multiplier REAL")

    idea_columns = {row["name"] for row in conn.execute("PRAGMA table_info(ideas)").fetchall()}
    for column in ("candidate_id", "alpha_id", "outcome", "sources_json"):
        if column not in idea_columns:
            conn.execute(f"ALTER TABLE ideas ADD COLUMN {column} TEXT")


def init_db(config: Config) -> None:
    config.ensure_dirs()
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    with connection(config) as conn:
        conn.executescript(schema)
        _apply_light_migrations(conn)
        row = conn.execute("SELECT MAX(version) AS version FROM schema_version").fetchone()
        if row is None or row["version"] is None:
            conn.execute(
                "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                (1, utc_now_iso()),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (?, ?)",
                (1, utc_now_iso()),
            )


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}
