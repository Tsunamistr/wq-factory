"""Expression candidate buffer."""

from __future__ import annotations

import uuid
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..expressions.arity import normalize_known_named_params
from ..expressions.hash import expression_hash, normalize_expression
from ..expressions.lint import ensure_valid
from ..platform.settings import canonical_settings
from ..utils.json import dumps
from ..utils.time import utc_now, utc_now_iso


def _candidate_id() -> str:
    return f"C-{uuid.uuid4().hex[:10]}"


def add_candidates(
    config: Config,
    items: list[dict[str, Any]],
    *,
    source: str = "brief",
    direction_id: str | None = None,
    dataset_id: str | None = None,
    dataset_ids: list[str] | None = None,
    region: str | None = None,
    delay: int | None = None,
    universe: str | None = None,
    priority: int = 100,
) -> int:
    added = 0
    now = utc_now_iso()
    with transaction(config) as conn:
        for item in items:
            expression = str(item.get("expression") or "").strip()
            if not expression:
                continue
            expression = normalize_known_named_params(expression)
            try:
                ensure_valid(expression)
            except ValueError:
                continue
            settings = canonical_settings(item.get("settings") or {})
            key = expression_hash(normalize_expression(expression), settings)
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO expression_candidates(
                    id, direction_id, source, dataset_id, dataset_ids, region, delay, universe,
                    expression, settings_json, expression_hash, hypothesis,
                    priority, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?)
                """,
                (
                    _candidate_id(),
                    direction_id,
                    source,
                    dataset_id,
                    dumps(dataset_ids or ([dataset_id] if dataset_id else [])),
                    region,
                    delay,
                    universe,
                    normalize_expression(expression),
                    dumps(settings),
                    key,
                    item.get("hypothesis"),
                    item.get("priority", priority),
                    now,
                    now,
                ),
            )
            added += cursor.rowcount
    return added


def count_new(config: Config) -> int:
    with connection(config) as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM expression_candidates WHERE status = 'NEW'").fetchone()
        return int(row["n"] or 0)


def claim_batches(config: Config, batch_size: int = 8, max_batches: int = 6) -> list[dict[str, Any]]:
    """Claim NEW candidates grouped by settings; return one dict per batch."""
    min_children = int(config.get("simulation.batch_min_children", 1) or 1)
    max_wait = int(config.get("simulation.batch_max_wait_seconds", 0) or 0)
    with transaction(config) as conn:
        if max_wait > 0 and min_children > 1:
            # Wait for a group to fill, but do not hold the oldest candidate
            # longer than max_wait. This keeps multi-simulation slots full
            # without starving small settings groups forever.
            from datetime import timedelta

            cutoff = (utc_now() - timedelta(seconds=max_wait)).isoformat(
                timespec="seconds"
            )
            settings_rows = conn.execute(
                "SELECT settings_json, COUNT(*) AS n, MIN(created_at) AS oldest "
                "FROM expression_candidates WHERE status = 'NEW' "
                "GROUP BY settings_json "
                "HAVING n >= ? OR oldest <= ? "
                "ORDER BY MIN(priority), MIN(created_at) LIMIT ?",
                (min_children, cutoff, max_batches),
            ).fetchall()
        else:
            settings_rows = conn.execute(
                "SELECT settings_json, COUNT(*) AS n, MIN(created_at) AS oldest "
                "FROM expression_candidates WHERE status = 'NEW' "
                "GROUP BY settings_json "
                "ORDER BY MIN(priority), MIN(created_at) LIMIT ?",
                (max_batches,),
            ).fetchall()
        batches = []
        for settings_row in settings_rows:
            settings_json = settings_row["settings_json"]
            rows = conn.execute(
                "SELECT * FROM expression_candidates WHERE status = 'NEW' AND settings_json = ? "
                "ORDER BY priority ASC, created_at ASC LIMIT ?",
                (settings_json, batch_size),
            ).fetchall()
            if not rows:
                continue
            ids = [row["id"] for row in rows]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE expression_candidates SET status = 'QUEUED', updated_at = ? WHERE id IN ({placeholders})",
                (utc_now_iso(), *ids),
            )
            batches.append(
                {
                    "settings_json": settings_json,
                    "items": [row_to_dict(row) for row in rows],
                }
            )
        return batches


def reconcile_stale(config: Config, older_than_minutes: int = 60) -> int:
    """Requeue candidates stuck in QUEUED without an alpha link, and sync rejects."""
    requeued = 0
    with transaction(config) as conn:
        cutoff = (utc_now_iso() if older_than_minutes <= 0 else None)
        if cutoff is None:
            from datetime import timedelta
            from ..utils.time import utc_now

            cutoff = (utc_now() - timedelta(minutes=older_than_minutes)).isoformat(timespec="seconds")
        cursor = conn.execute(
            "UPDATE expression_candidates SET status = 'NEW', updated_at = ? "
            "WHERE status = 'QUEUED' AND alpha_id IS NULL AND updated_at < ?",
            (utc_now_iso(), cutoff),
        )
        requeued = cursor.rowcount
        conn.execute(
            "UPDATE expression_candidates SET status = 'REJECTED', updated_at = ? "
            "WHERE alpha_id IN (SELECT id FROM alphas WHERE status IN ('REJECTED','CHECK_FAILED'))",
            (utc_now_iso(),),
        )
    return requeued


def reconcile_failed_simulations(config: Config, older_than_minutes: int = 30) -> int:
    """Close alphas whose simulation jobs all died without an alpha.

    A simulation that exhausts its retries leaves the alpha and its candidate
    in QUEUED forever, because the planner only claims NEW candidates. This
    reconciles those orphans so the buffer does not silently leak work.
    """
    from datetime import timedelta

    cutoff = (utc_now() - timedelta(minutes=older_than_minutes)).isoformat(timespec="seconds")
    active = ("QUEUED", "RUNNING", "WAITING_PLATFORM", "RETRY")
    placeholders = ",".join("?" for _ in active)
    reconciled = 0
    with transaction(config) as conn:
        rows = conn.execute(
            "SELECT id FROM alphas WHERE status = 'QUEUED' AND platform_alpha_id IS NULL AND created_at < ?",
            (cutoff,),
        ).fetchall()
        now = utc_now_iso()
        for row in rows:
            alpha_id = row["id"]
            active_job = conn.execute(
                f"SELECT 1 FROM jobs WHERE job_type LIKE 'SIMULATE%' AND status IN ({placeholders}) "
                "AND payload_json LIKE ? LIMIT 1",
                (*active, f"%{alpha_id}%"),
            ).fetchone()
            if active_job is not None:
                continue
            conn.execute(
                "UPDATE alphas SET status = 'REJECTED', decision = 'kill', "
                "decision_reason = ?, updated_at = ? WHERE id = ?",
                ("simulation failed before producing an alpha", now, alpha_id),
            )
            conn.execute(
                "UPDATE expression_candidates SET status = 'REJECTED', updated_at = ? WHERE alpha_id = ?",
                (now, alpha_id),
            )
            reconciled += 1
    return reconciled


def get_candidate_for_alpha(config: Config, alpha_id: str) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT * FROM expression_candidates WHERE alpha_id = ? ORDER BY created_at DESC LIMIT 1",
            (alpha_id,),
        ).fetchone()
        return row_to_dict(row)


def mark_candidate_status(config: Config, candidate_id: str, status: str) -> None:
    with transaction(config) as conn:
        conn.execute(
            "UPDATE expression_candidates SET status = ?, updated_at = ? WHERE id = ?",
            (status, utc_now_iso(), candidate_id),
        )


def mark_by_alpha(config: Config, alpha_id: str, status: str) -> None:
    with transaction(config) as conn:
        conn.execute(
            "UPDATE expression_candidates SET status = ?, updated_at = ? WHERE alpha_id = ?",
            (status, utc_now_iso(), alpha_id),
        )


def link_candidate_alpha(config: Config, candidate_id: str, alpha_id: str) -> None:
    with transaction(config) as conn:
        conn.execute(
            "UPDATE expression_candidates SET alpha_id = ?, updated_at = ? WHERE id = ?",
            (alpha_id, utc_now_iso(), candidate_id),
        )


def list_candidates(config: Config, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    with connection(config) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM expression_candidates WHERE status = ? ORDER BY priority, created_at LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM expression_candidates ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [row_to_dict(row) for row in rows]


def status_counts(config: Config) -> dict[str, int]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM expression_candidates GROUP BY status"
        ).fetchall()
        return {row["status"]: int(row["n"]) for row in rows}
