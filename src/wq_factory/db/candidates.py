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
    penalty_map = config.get("research.region_priority_penalty") or {}
    if region and isinstance(penalty_map, dict):
        priority = int(priority) + int(penalty_map.get(str(region).upper(), 0) or 0)
    bonus_map = config.get("research.region_priority_bonus") or {}
    if region and isinstance(bonus_map, dict):
        priority = int(priority) - int(bonus_map.get(str(region).upper(), 0) or 0)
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


def candidate_hash(expression: str, settings: dict[str, Any] | None) -> str:
    """Hash exactly the way ``add_candidates`` does."""
    text = normalize_known_named_params(str(expression or "").strip())
    return expression_hash(normalize_expression(text), canonical_settings(settings or {}))


def existing_hashes(config: Config, hashes: list[str]) -> set[str]:
    """Return which expression hashes already occupy the candidate table.

    The table has a UNIQUE index on ``expression_hash`` and keeps every
    historical row, including rejected ones, so a generator that re-emits the
    same expressions adds nothing. Callers use this to skip known hashes and
    keep looking deeper in their candidate pool.
    """
    values = [value for value in dict.fromkeys(hashes) if value]
    found: set[str] = set()
    if not values:
        return found
    with connection(config) as conn:
        chunk_size = 400
        for start in range(0, len(values), chunk_size):
            chunk = values[start : start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT expression_hash FROM expression_candidates "
                f"WHERE expression_hash IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            found.update(str(row["expression_hash"]) for row in rows)
    return found


def filter_existing(
    config: Config, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Drop candidate items whose expression/settings pair already exists."""
    if not items:
        return []
    keys: list[str | None] = []
    for item in items:
        try:
            keys.append(
                candidate_hash(item.get("expression") or "", item.get("settings") or {})
            )
        except Exception:  # noqa: BLE001 - invalid items are dropped by add_candidates
            keys.append(None)
    present = existing_hashes(config, [key for key in keys if key])
    return [
        item
        for item, key in zip(items, keys)
        if key is not None and key not in present
    ]


def count_new_for_datasets(
    config: Config, dataset_ids: set[str] | list[str]
) -> int:
    """NEW candidates that belong to the given datasets (theme supply)."""
    values = [str(value) for value in dict.fromkeys(dataset_ids or []) if value]
    if not values:
        return 0
    total = 0
    with connection(config) as conn:
        chunk_size = 400
        for start in range(0, len(values), chunk_size):
            chunk = values[start : start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM expression_candidates "
                f"WHERE status = 'NEW' AND dataset_id IN ({placeholders})",
                tuple(chunk),
            ).fetchone()
            total += int(row["n"] or 0)
    return total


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


def requeue_by_alpha(
    config: Config,
    alpha_ids: list[str],
    *,
    reason: str,
    max_retries: int = 2,
    priority_penalty: int = 20,
) -> dict[str, int]:
    """Put transiently failed expressions back into the NEW pool.

    Deterministic validation failures should stay rejected; this helper is for
    rate-limit/timeout/platform failures. Each expression is retried at most
    ``max_retries`` times, then marked DEAD so it cannot loop forever. The old
    alpha is detached from the candidate; the next simulation creates a new
    alpha from the same expression/settings.
    """
    if not alpha_ids:
        return {"requeued": 0, "dead": 0, "missing": 0}
    placeholders = ",".join("?" for _ in alpha_ids)
    now = utc_now_iso()
    requeued = 0
    dead = 0
    missing = 0
    with transaction(config) as conn:
        rows = conn.execute(
            f"SELECT id, retry_count, priority, hypothesis FROM expression_candidates "
            f"WHERE alpha_id IN ({placeholders})",
            tuple(alpha_ids),
        ).fetchall()
        found = {row["id"] for row in rows}
        for row in rows:
            retry_count = int(row["retry_count"] or 0)
            note = f"requeued after transient simulation failure: {reason}"[:500]
            hypothesis = str(row["hypothesis"] or "")
            if note not in hypothesis:
                hypothesis = f"{hypothesis} | {note}" if hypothesis else note
            if retry_count >= max_retries:
                conn.execute(
                    "UPDATE expression_candidates SET status = 'DEAD', alpha_id = NULL, "
                    "hypothesis = ?, updated_at = ? WHERE id = ?",
                    (hypothesis, now, row["id"]),
                )
                dead += 1
                continue
            conn.execute(
                "UPDATE expression_candidates SET status = 'NEW', alpha_id = NULL, "
                "retry_count = ?, priority = ?, hypothesis = ?, updated_at = ? WHERE id = ?",
                (
                    retry_count + 1,
                    int(row["priority"] or 100) + max(0, priority_penalty),
                    hypothesis,
                    now,
                    row["id"],
                ),
            )
            requeued += 1
    missing = max(0, len(set(alpha_ids)) - len(found))
    return {"requeued": requeued, "dead": dead, "missing": missing}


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
