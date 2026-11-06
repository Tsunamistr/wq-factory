"""Compute report facts from the database.

The numbers in reports come from here, never from the LLM.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict
from ..policies import budget, submission
from ..policies.direction import get_active_direction
from ..utils.json import loads
from ..utils.time import DEFAULT_TZ, date_local, local_now


def _day_bounds_utc(date_str: str) -> tuple[str, str]:
    start = datetime.fromisoformat(f"{date_str}T00:00:00").replace(tzinfo=DEFAULT_TZ)
    end = start + timedelta(days=1)
    return (
        start.astimezone(timezone.utc).isoformat(timespec="seconds"),
        end.astimezone(timezone.utc).isoformat(timespec="seconds"),
    )


def _range_bounds_utc(start_date: str, end_date: str) -> tuple[str, str]:
    start = datetime.fromisoformat(f"{start_date}T00:00:00").replace(tzinfo=DEFAULT_TZ)
    end = datetime.fromisoformat(f"{end_date}T00:00:00").replace(tzinfo=DEFAULT_TZ) + timedelta(days=1)
    return (
        start.astimezone(timezone.utc).isoformat(timespec="seconds"),
        end.astimezone(timezone.utc).isoformat(timespec="seconds"),
    )


def _job_expression_count(job: dict[str, Any]) -> int:
    payload = loads(job.get("payload_json"), {}) or {}
    if job.get("job_type") == "SIMULATE_BATCH":
        return len(payload.get("items") or [])
    if job.get("job_type") == "SIMULATE_SINGLE":
        return 1
    return 0


def _job_stats(config: Config, start: str, end: str) -> dict[str, Any]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE created_at >= ? AND created_at < ?",
            (start, end),
        ).fetchall()
    jobs = [row_to_dict(row) for row in rows]
    sim_jobs = [job for job in jobs if str(job.get("job_type", "")).startswith("SIMULATE")]
    return {
        "total": len(jobs),
        "sim_jobs": len(sim_jobs),
        "sim_expressions": sum(_job_expression_count(job) for job in sim_jobs),
        "succeeded": len([job for job in jobs if job.get("status") == "SUCCEEDED"]),
        "failed": len([job for job in jobs if job.get("status") in {"FAILED", "DEAD_LETTER"}]),
        "waiting": len([job for job in jobs if job.get("status") == "WAITING_PLATFORM"]),
    }


def _alpha_stats(config: Config, start: str, end: str) -> dict[str, Any]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT * FROM alphas WHERE created_at >= ? AND created_at < ?",
            (start, end),
        ).fetchall()
    alphas = [row_to_dict(row) for row in rows]
    status_counts: dict[str, int] = {}
    for alpha in alphas:
        status_counts[alpha["status"]] = status_counts.get(alpha["status"], 0) + 1
    return {
        "total": len(alphas),
        "status_counts": status_counts,
        "simulated": len([a for a in alphas if a.get("platform_alpha_id")]),
    }


def _evaluation_stats(config: Config, start: str, end: str) -> dict[str, Any]:
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT e.*, a.expression, a.platform_alpha_id, a.direction_id
            FROM evaluations e JOIN alphas a ON a.id = e.alpha_id
            WHERE e.created_at >= ? AND e.created_at < ?
            ORDER BY e.quality_score DESC
            """,
            (start, end),
        ).fetchall()
    evaluations = [row_to_dict(row) for row in rows]
    tiers: dict[str, int] = {}
    for evaluation in evaluations:
        tier = str(evaluation.get("tier") or "UNKNOWN")
        tiers[tier] = tiers.get(tier, 0) + 1
    return {
        "total": len(evaluations),
        "tiers": tiers,
        "top": evaluations[:10],
    }


def _submission_stats(config: Config, start: str, end: str) -> dict[str, Any]:
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT s.*, a.expression, a.direction_id
            FROM submissions s JOIN alphas a ON a.id = s.alpha_id
            WHERE COALESCE(s.submitted_at, s.created_at) >= ?
              AND COALESCE(s.submitted_at, s.created_at) < ?
            ORDER BY COALESCE(s.submitted_at, s.created_at) DESC
            """,
            (start, end),
        ).fetchall()
    submissions = [row_to_dict(row) for row in rows]
    return {
        "total": len(submissions),
        "submitted": len([s for s in submissions if s.get("status") == "SUBMITTED"]),
        "dry_run": len([s for s in submissions if s.get("status") == "DRY_RUN"]),
        "rejected": len([s for s in submissions if s.get("status") == "REJECTED"]),
        "records": submissions[:10],
    }


def _knowledge_stats(config: Config, start: str, end: str) -> dict[str, Any]:
    with connection(config) as conn:
        def count(table: str) -> int:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM {table} WHERE created_at >= ? AND created_at < ?",
                (start, end),
            ).fetchone()
            return int(row["n"] or 0)

        lessons = conn.execute(
            "SELECT * FROM lessons WHERE created_at >= ? AND created_at < ? ORDER BY created_at DESC LIMIT 10",
            (start, end),
        ).fetchall()
        highlights = conn.execute(
            "SELECT * FROM highlights WHERE created_at >= ? AND created_at < ? ORDER BY created_at DESC LIMIT 10",
            (start, end),
        ).fetchall()
        ideas = conn.execute(
            "SELECT * FROM ideas WHERE created_at >= ? AND created_at < ? ORDER BY priority ASC LIMIT 10",
            (start, end),
        ).fetchall()
        lessons_count = count("lessons")
        highlights_count = count("highlights")
        ideas_count = count("ideas")
    return {
        "lessons_count": lessons_count,
        "highlights_count": highlights_count,
        "ideas_count": ideas_count,
        "lessons": [row_to_dict(row) for row in lessons],
        "highlights": [row_to_dict(row) for row in highlights],
        "ideas": [row_to_dict(row) for row in ideas],
    }


def _direction_summary(config: Config) -> dict[str, Any] | None:
    direction = get_active_direction(config)
    if not direction:
        return None
    return {
        "id": direction["id"],
        "status": direction["status"],
        "region": direction["region"],
        "delay": direction["delay"],
        "universe": direction["universe"],
        "dataset_family": direction["dataset_family"],
        "target_pyramids": loads(direction.get("target_pyramids"), []),
        "target_themes": loads(direction.get("target_themes"), []),
        "started_at": direction.get("started_at"),
        "submittable_count": direction.get("submittable_count"),
        "submitted_count": direction.get("submitted_count"),
        "pyramids_lit": direction.get("pyramids_lit"),
    }


def daily_facts(config: Config, date_str: str | None = None) -> dict[str, Any]:
    date_str = date_str or date_local()
    start, end = _day_bounds_utc(date_str)
    return {
        "kind": "daily",
        "date": date_str,
        "generated_at": local_now().isoformat(timespec="seconds"),
        "direction": _direction_summary(config),
        "jobs": _job_stats(config, start, end),
        "alphas": _alpha_stats(config, start, end),
        "evaluations": _evaluation_stats(config, start, end),
        "submissions": _submission_stats(config, start, end),
        "knowledge": _knowledge_stats(config, start, end),
        "budget": budget.status(config),
        "submission_policy": submission.status(config),
    }


def direction_facts(config: Config, direction_id: str) -> dict[str, Any]:
    with connection(config) as conn:
        direction_row = conn.execute("SELECT * FROM directions WHERE id = ?", (direction_id,)).fetchone()
        if direction_row is None:
            raise ValueError(f"Direction not found: {direction_id}")
        direction = row_to_dict(direction_row) or {}
        direction["target_pyramids"] = loads(direction.get("target_pyramids"), [])
        direction["target_themes"] = loads(direction.get("target_themes"), [])

        alpha_rows = conn.execute(
            "SELECT * FROM alphas WHERE direction_id = ? ORDER BY created_at ASC",
            (direction_id,),
        ).fetchall()
        alphas = [row_to_dict(row) for row in alpha_rows]

        eval_rows = conn.execute(
            """
            WITH latest AS (
                SELECT e.*, ROW_NUMBER() OVER (PARTITION BY e.alpha_id ORDER BY e.created_at DESC, e.id DESC) AS rn
                FROM evaluations e
            )
            SELECT e.*, a.expression
            FROM latest e JOIN alphas a ON a.id = e.alpha_id
            WHERE a.direction_id = ? AND e.rn = 1
            ORDER BY e.quality_score DESC
            """,
            (direction_id,),
        ).fetchall()
        evaluations = [row_to_dict(row) for row in eval_rows]

        submission_rows = conn.execute(
            """
            SELECT s.*, a.expression
            FROM submissions s JOIN alphas a ON a.id = s.alpha_id
            WHERE a.direction_id = ?
            ORDER BY s.created_at DESC
            """,
            (direction_id,),
        ).fetchall()
        submissions = [row_to_dict(row) for row in submission_rows]

        lessons = [
            row_to_dict(row)
            for row in conn.execute(
                "SELECT * FROM lessons WHERE scope_id = ? ORDER BY created_at DESC LIMIT 20",
                (direction_id,),
            ).fetchall()
        ]
        highlights = [
            row_to_dict(row)
            for row in conn.execute(
                "SELECT * FROM highlights WHERE scope_id = ? ORDER BY created_at DESC LIMIT 20",
                (direction_id,),
            ).fetchall()
        ]
        ideas = [
            row_to_dict(row)
            for row in conn.execute(
                "SELECT * FROM ideas WHERE scope_id = ? ORDER BY priority ASC LIMIT 20",
                (direction_id,),
            ).fetchall()
        ]

    return {
        "kind": "direction",
        "generated_at": local_now().isoformat(timespec="seconds"),
        "direction": direction,
        "alphas": alphas,
        "evaluations": evaluations,
        "submissions": submissions,
        "lessons": lessons,
        "highlights": highlights,
        "ideas": ideas,
        "counts": {
            "alphas": len(alphas),
            "simulated": len([a for a in alphas if a.get("platform_alpha_id")]),
            "evaluated": len(evaluations),
            "submittable": len([e for e in evaluations if e.get("tier") in {"A", "B"}]),
            "submitted": len([s for s in submissions if s.get("status") == "SUBMITTED"]),
        },
    }


def cycle_facts(config: Config, start_dt: datetime, end_dt: datetime) -> dict[str, Any]:
    """Facts for one quota cycle (start/end are timezone-aware datetimes)."""
    start = start_dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    end = end_dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    date_str = end_dt.astimezone(DEFAULT_TZ).strftime("%Y-%m-%d")
    return {
        "kind": "cycle",
        "date": date_str,
        "cycle_start": start,
        "cycle_end": end,
        "generated_at": local_now().isoformat(timespec="seconds"),
        "direction": _direction_summary(config),
        "jobs": _job_stats(config, start, end),
        "alphas": _alpha_stats(config, start, end),
        "evaluations": _evaluation_stats(config, start, end),
        "submissions": _submission_stats(config, start, end),
        "knowledge": _knowledge_stats(config, start, end),
        "budget": budget.status(config),
        "submission_policy": submission.status(config, now=end_dt),
    }


def range_facts(config: Config, start_date: str, end_date: str, kind: str) -> dict[str, Any]:
    start, end = _range_bounds_utc(start_date, end_date)
    return {
        "kind": kind,
        "start_date": start_date,
        "end_date": end_date,
        "generated_at": local_now().isoformat(timespec="seconds"),
        "direction": _direction_summary(config),
        "jobs": _job_stats(config, start, end),
        "alphas": _alpha_stats(config, start, end),
        "evaluations": _evaluation_stats(config, start, end),
        "submissions": _submission_stats(config, start, end),
        "knowledge": _knowledge_stats(config, start, end),
        "budget": budget.status(config),
    }
