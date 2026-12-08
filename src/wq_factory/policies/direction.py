"""Direction state machine and persistence."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..logging import get_logger
from ..utils.json import dumps, loads
from ..utils.time import parse_iso, utc_now, utc_now_iso

logger = get_logger("policies.direction")

STATUS_CANDIDATE = "CANDIDATE"
STATUS_ACTIVE = "ACTIVE"
STATUS_GRADUATED = "GRADUATED"
STATUS_ABANDONED = "ABANDONED"
STATUS_PAUSED = "PAUSED"


def _new_direction_id(region: str, delay: int, dataset_family: str | None) -> str:
    family = (dataset_family or "general").upper().replace(" ", "_")[:10]
    return f"D-{region}-D{delay}-{family}-{uuid.uuid4().hex[:4].upper()}"


def create_direction(
    config: Config,
    *,
    region: str,
    delay: int,
    universe: str,
    dataset_family: str | None = None,
    target_pyramids: list[str] | None = None,
    target_themes: list[str] | None = None,
    hypothesis_family: str | None = None,
    thesis: str | None = None,
    is_exploration: bool = False,
    status: str = STATUS_CANDIDATE,
) -> dict[str, Any]:
    direction_id = _new_direction_id(region, delay, dataset_family)
    now = utc_now_iso()
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO directions(
                id, status, region, delay, universe, dataset_family,
                target_pyramids, target_themes, hypothesis_family, thesis,
                started_at, created_at, updated_at, is_exploration
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                direction_id,
                status,
                region,
                delay,
                universe,
                dataset_family,
                dumps(target_pyramids or []),
                dumps(target_themes or []),
                hypothesis_family,
                thesis,
                now if status == STATUS_ACTIVE else None,
                now,
                now,
                1 if is_exploration else 0,
            ),
        )
        row = conn.execute("SELECT * FROM directions WHERE id = ?", (direction_id,)).fetchone()
        return row_to_dict(row) or {}


def get_direction(config: Config, direction_id: str) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute("SELECT * FROM directions WHERE id = ?", (direction_id,)).fetchone()
        return row_to_dict(row)


def get_active_direction(config: Config) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT * FROM directions WHERE status = ? ORDER BY started_at DESC LIMIT 1",
            (STATUS_ACTIVE,),
        ).fetchone()
        return row_to_dict(row)


def list_directions(config: Config, status: str | None = None) -> list[dict[str, Any]]:
    with connection(config) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM directions WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM directions ORDER BY created_at DESC").fetchall()
        return [row_to_dict(row) for row in rows]


def activate_direction(config: Config, direction_id: str) -> dict[str, Any]:
    now = utc_now_iso()
    with transaction(config) as conn:
        # Exactly one direction may be ACTIVE. The CLI's `create --activate`
        # used to leave the previous direction active, which made the scheduler
        # and the dashboard disagree about the current region.
        conn.execute(
            "UPDATE directions SET status = ?, switch_reason = ?, updated_at = ? "
            "WHERE status = ? AND id != ?",
            (
                STATUS_ABANDONED,
                f"superseded_by_{direction_id}",
                now,
                STATUS_ACTIVE,
                direction_id,
            ),
        )
        conn.execute(
            "UPDATE directions SET status = ?, started_at = COALESCE(started_at, ?), updated_at = ? "
            "WHERE id = ?",
            (STATUS_ACTIVE, now, now, direction_id),
        )
        row = conn.execute("SELECT * FROM directions WHERE id = ?", (direction_id,)).fetchone()
        return row_to_dict(row) or {}


def update_direction(config: Config, direction_id: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = utc_now_iso()
    assignments = ", ".join(f"{key} = ?" for key in fields)
    values = list(fields.values()) + [direction_id]
    with transaction(config) as conn:
        conn.execute(f"UPDATE directions SET {assignments} WHERE id = ?", values)


def record_submittable(config: Config, direction_id: str | None) -> None:
    if not direction_id:
        return
    now = utc_now_iso()
    with transaction(config) as conn:
        conn.execute(
            """
            UPDATE directions
            SET submittable_count = submittable_count + 1,
                last_submittable_at = ?,
                last_progress_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (now, now, now, direction_id),
        )


def record_submitted(config: Config, direction_id: str | None, pyramids_lit: int = 0) -> None:
    if not direction_id:
        return
    now = utc_now_iso()
    with transaction(config) as conn:
        conn.execute(
            """
            UPDATE directions
            SET submitted_count = submitted_count + 1,
                pyramids_lit = pyramids_lit + ?,
                last_progress_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (max(0, pyramids_lit), now, now, direction_id),
        )


def valid_submittable_stats(
    config: Config, direction_id: str | None
) -> tuple[int, str | None]:
    """Count currently valid A/B alphas for a direction.

    A Tier A/B alpha that was later rejected (for example by Power Pool
    correlation) must not keep the direction alive forever.
    """
    if not direction_id:
        return 0, None
    with connection(config) as conn:
        row = conn.execute(
            """
            SELECT COUNT(DISTINCT a.id) AS n, MAX(e.created_at) AS last
            FROM alphas a
            LEFT JOIN evaluations e ON e.alpha_id = a.id
            WHERE a.direction_id = ?
              AND a.tier IN ('A', 'B')
              AND a.status NOT IN ('REJECTED', 'CHECK_FAILED')
            """,
            (direction_id,),
        ).fetchone()
    return int(row["n"] or 0) if row else 0, (row["last"] if row else None)


def recompute_direction_stats(config: Config, direction_id: str | None = None) -> int:
    """Refresh cached direction counters from the actual alpha state."""
    with connection(config) as conn:
        if direction_id:
            ids = [direction_id]
        else:
            ids = [
                str(row["id"])
                for row in conn.execute("SELECT id FROM directions").fetchall()
            ]
        submitted_by_id: dict[str, int] = {}
        for row in conn.execute(
            """
            SELECT a.direction_id AS direction_id, COUNT(*) AS n
            FROM submissions s JOIN alphas a ON a.id = s.alpha_id
            WHERE s.status = 'SUBMITTED' AND a.direction_id IS NOT NULL
            GROUP BY a.direction_id
            """
        ).fetchall():
            submitted_by_id[str(row["direction_id"])] = int(row["n"])
    updated = 0
    for did in ids:
        count, last = valid_submittable_stats(config, did)
        submitted = submitted_by_id.get(did, 0)
        with transaction(config) as conn:
            conn.execute(
                """
                UPDATE directions
                SET submittable_count = ?, last_submittable_at = ?,
                    submitted_count = ?, updated_at = ?
                WHERE id = ?
                """,
                (count, last, submitted, utc_now_iso(), did),
            )
        updated += 1
    return updated


def _days_between(start: str | None, end: datetime) -> float:
    parsed = parse_iso(start)
    if parsed is None:
        return 0.0
    return max(0.0, (end - parsed).total_seconds() / 86400.0)


def evaluate_switch(
    config: Config,
    direction: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or utc_now()
    min_days = float(config.get("research.direction_min_days", 1))
    max_days_without = float(config.get("research.direction_no_submittable_days", 3))

    days_active = _days_between(direction.get("started_at") or direction.get("created_at"), now)
    valid_count, valid_last = valid_submittable_stats(config, direction.get("id"))
    last_progress = (
        valid_last
        or direction.get("started_at")
        or direction.get("created_at")
    )
    days_without = _days_between(last_progress, now)
    pyramids_lit = int(direction.get("pyramids_lit") or 0)
    submittable = valid_count

    if pyramids_lit >= 1:
        return {
            "should_switch": True,
            "reason": "pyramid_lit",
            "days_active": round(days_active, 2),
            "days_without_submittable": round(days_without, 2),
            "pyramids_lit": pyramids_lit,
        }

    if days_active >= min_days and days_without >= max_days_without:
        return {
            "should_switch": True,
            "reason": "no_submittable_3d",
            "days_active": round(days_active, 2),
            "days_without_submittable": round(days_without, 2),
            "pyramids_lit": pyramids_lit,
        }

    return {
        "should_switch": False,
        "reason": "continue",
        "days_active": round(days_active, 2),
        "days_without_submittable": round(days_without, 2),
        "pyramids_lit": pyramids_lit,
        "submittable_count": submittable,
    }


def close_direction(config: Config, direction_id: str, status: str, reason: str) -> None:
    if status not in {STATUS_GRADUATED, STATUS_ABANDONED}:
        raise ValueError("status must be GRADUATED or ABANDONED")
    now = utc_now_iso()
    with transaction(config) as conn:
        conn.execute(
            """
            UPDATE directions
            SET status = ?, ended_at = ?, switch_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, now, reason, now, direction_id),
        )


def switch_to(config: Config, new_direction_id: str, reason: str) -> dict[str, Any]:
    current = get_active_direction(config)
    if current:
        status = STATUS_GRADUATED if reason == "pyramid_lit" else STATUS_ABANDONED
        close_direction(config, current["id"], status, reason)
    activated = activate_direction(config, new_direction_id)
    logger.info("Switched direction from %s to %s (%s)", current["id"] if current else None, new_direction_id, reason)
    return activated


def target_pyramids(direction: dict[str, Any]) -> list[str]:
    return loads(direction.get("target_pyramids"), []) or []


def target_themes(direction: dict[str, Any]) -> list[str]:
    """Theme ids this direction was created against.

    Returns local theme ids (``themes.yaml``) or platform theme names. Callers
    use it as a guard: a candidate whose settings would not match any of these
    themes is not worth a simulation slot when the direction is theme-driven.
    """
    return loads(direction.get("target_themes"), []) or []


def direction_themes_active(
    config: Config, direction: dict[str, Any]
) -> list[dict[str, Any]]:
    """Target themes of ``direction`` that are active today and match its region.

    An empty result means either the direction has no target theme, or every
    target has expired. The caller decides whether that is a problem.
    """
    wanted = {str(item).strip().lower() for item in target_themes(direction) if str(item).strip()}
    if not wanted:
        return []
    from ..research.themes import active_themes  # local import: avoid a cycle

    region = str(direction.get("region") or "").upper() or None
    delay = direction.get("delay")
    matches = []
    for theme in active_themes(config, region=region, delay=delay):
        keys = {
            str(theme.get("id") or "").strip().lower(),
            str(theme.get("name") or "").strip().lower(),
        }
        if keys & wanted:
            matches.append(theme)
    return matches
