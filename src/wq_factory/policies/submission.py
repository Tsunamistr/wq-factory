"""Daily submission policy."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict
from ..utils.time import local_now, parse_iso
from . import quota


def cutoff_reached(config: Config, now: datetime | None = None) -> bool:
    return quota.cutoff_reached(config, now)


def daily_counts(config: Config, now: datetime | None = None) -> dict[str, int]:
    now = now or local_now().astimezone()
    start = quota.cycle_start(config, now)
    end = quota.next_reset(config, now)
    counts = {"A": 0, "B": 0, "total": 0}
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT tier, submitted_at FROM submissions WHERE status IN ('SUBMITTED','SUBMITTING')"
        ).fetchall()
    for row in rows:
        submitted = parse_iso(row["submitted_at"])
        if submitted is None:
            continue
        if start <= submitted < end:
            counts["total"] += 1
            tier = row["tier"]
            if tier in counts:
                counts[tier] += 1
    return counts


def can_submit(config: Config, tier: str) -> tuple[bool, str]:
    if not bool(config.get("submission.auto_submit", True)):
        return False, "auto_submit is disabled"
    counts = daily_counts(config)
    daily_max = int(config.get("submission.daily_max", 3))
    if counts["total"] >= daily_max:
        return False, f"daily submission limit reached ({daily_max})"
    if tier == "B":
        tier_b_max = int(config.get("submission.tier_b_max_per_day", 1))
        if counts["B"] >= tier_b_max:
            return False, f"tier B daily limit reached ({tier_b_max})"
    return True, "ok"


def select_candidates(config: Config, limit: int = 5) -> list[dict[str, Any]]:
    query = """
        WITH latest AS (
            SELECT e.*,
                   ROW_NUMBER() OVER (PARTITION BY e.alpha_id ORDER BY e.created_at DESC, e.id DESC) AS rn
            FROM evaluations e
        )
        SELECT a.id AS local_alpha_id, a.platform_alpha_id, a.expression, a.direction_id,
               a.pool, e.tier, e.quality_score, e.sharpe, e.fitness, e.turnover, e.created_at AS evaluated_at
        FROM latest e
        JOIN alphas a ON a.id = e.alpha_id
        WHERE e.rn = 1
          AND e.tier IN ('A', 'B')
          AND e.hard_gate = 'PASS'
          AND a.platform_alpha_id IS NOT NULL
          AND a.id NOT IN (
              SELECT alpha_id FROM submissions WHERE status IN ('SUBMITTED','SUBMITTING')
          )
        ORDER BY CASE e.tier WHEN 'A' THEN 0 ELSE 1 END, e.quality_score DESC
        LIMIT ?
    """
    with connection(config) as conn:
        rows = conn.execute(query, (limit,)).fetchall()
        return [row_to_dict(row) for row in rows]


def status(config: Config, now: datetime | None = None) -> dict[str, Any]:
    counts = daily_counts(config, now)
    quota_status = quota.status(config, now)
    return {
        "cycle": quota_status,
        "cutoff": quota_status["cutoff_at"],
        "cutoff_reached": quota_status["cutoff_reached"],
        "auto_submit": bool(config.get("submission.auto_submit", True)),
        "daily_min": int(config.get("submission.daily_min", 1)),
        "daily_max": int(config.get("submission.daily_max", 3)),
        "counts": counts,
        "candidates": select_candidates(config, limit=5),
    }
