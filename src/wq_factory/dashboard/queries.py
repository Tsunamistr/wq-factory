"""Read-only SQLite queries for the dashboard.

Every helper returns plain dicts/lists so the same payload can be rendered by
Jinja2 or serialized as JSON.  The connection is opened with SQLite's
``mode=ro`` URI so the dashboard can never write to the live database.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from wq_factory.agents.state import read_agent_states
from wq_factory.config import Config
from wq_factory.utils.time import DEFAULT_TZ, parse_iso, utc_now

SIM_TYPES = ("SIMULATE_BATCH", "SIMULATE_SINGLE")
ACTIVE_JOB_STATUSES = ("QUEUED", "RUNNING", "WAITING_PLATFORM", "RETRY")


# ---------------------------------------------------------------------------
# connection / generic helpers


def connect_ro(db_path: Path | str) -> sqlite3.Connection:
    """Open a strictly read-only SQLite connection."""
    path = Path(db_path).expanduser().resolve()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA query_only = ON")
    return conn


def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def cst(value: str | datetime | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Convert a stored UTC timestamp to an Asia/Shanghai display string."""
    if value is None:
        return ""
    if isinstance(value, str):
        parsed = parse_iso(value)
        if parsed is None:
            return value
        value = parsed
    return value.astimezone(DEFAULT_TZ).strftime(fmt)


def _since_utc(hours: int) -> str:
    return (utc_now() - timedelta(hours=hours)).astimezone(timezone.utc).isoformat(
        timespec="seconds"
    )


def _truncate(value: Any, limit: int = 300) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _json_loads(value: Any) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# counters


def job_counts(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    rows = conn.execute(
        "SELECT job_type, status, COUNT(*) AS n FROM jobs GROUP BY job_type, status"
    ).fetchall()
    result: dict[str, dict[str, int]] = {}
    for row in rows:
        result.setdefault(str(row["job_type"]), {})[str(row["status"])] = int(row["n"])
    return result


def _active_jobs(conn: sqlite3.Connection, job_type: str) -> int:
    placeholders = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM jobs WHERE job_type = ? AND status IN ({placeholders})",
        (job_type, *ACTIVE_JOB_STATUSES),
    ).fetchone()
    return int(row["n"] or 0)


def pipeline_counts(conn: sqlite3.Connection) -> dict[str, Any]:
    candidates = {
        str(row["status"]): int(row["n"])
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM expression_candidates GROUP BY status"
        ).fetchall()
    }
    alphas = {
        str(row["status"]): int(row["n"])
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM alphas GROUP BY status").fetchall()
    }
    tiers = {
        str(row["tier"] or "UNKNOWN"): int(row["n"])
        for row in conn.execute(
            """
            WITH latest AS (
                SELECT tier, ROW_NUMBER() OVER (
                    PARTITION BY alpha_id ORDER BY created_at DESC, id DESC
                ) AS rn
                FROM evaluations
            )
            SELECT tier, COUNT(*) AS n FROM latest WHERE rn = 1 GROUP BY tier
            """
        ).fetchall()
    }
    # A/B are actionable only while the alpha is still submittable. Historical
    # evaluations keep their tier after the alpha is rejected or fails a check,
    # so counting every latest tier made the pipeline show phantoms.
    submittable = {"A": 0, "B": 0}
    for row in conn.execute(
        """
        WITH latest AS (
            SELECT alpha_id, tier, hard_gate, ROW_NUMBER() OVER (
                PARTITION BY alpha_id ORDER BY created_at DESC, id DESC
            ) AS rn
            FROM evaluations
        )
        SELECT l.tier, COUNT(*) AS n
        FROM latest l
        JOIN alphas a ON a.id = l.alpha_id
        WHERE l.rn = 1
          AND l.tier IN ('A', 'B')
          AND l.hard_gate = 'PASS'
          AND a.status = 'EVALUATED'
          AND a.platform_alpha_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM submissions s
              WHERE s.alpha_id = a.id AND s.status IN ('SUBMITTED', 'SUBMITTING')
          )
        GROUP BY l.tier
        """
    ).fetchall():
        submittable[str(row["tier"])] = int(row["n"])
    sim_active = sum(_active_jobs(conn, job_type) for job_type in SIM_TYPES)
    check_active = _active_jobs(conn, "CHECK")
    check_queue = int(
        (
            conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE job_type = 'CHECK' AND status = 'QUEUED'"
            ).fetchone()
        )["n"]
        or 0
    )
    since = _since_utc(24)
    check_failed_24h = int(
        (
            conn.execute(
                "SELECT COUNT(*) AS n FROM jobs "
                "WHERE job_type = 'CHECK' AND status = 'FAILED' AND created_at >= ?",
                (since,),
            ).fetchone()
        )["n"]
        or 0
    )
    dead_letter_24h = int(
        (
            conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE status = 'DEAD_LETTER' AND created_at >= ?",
                (since,),
            ).fetchone()
        )["n"]
        or 0
    )
    simulated_without_eval = int(
        (
            conn.execute(
                """
                SELECT COUNT(*) AS n FROM alphas a
                WHERE a.status = 'SIMULATED'
                  AND NOT EXISTS (SELECT 1 FROM evaluations e WHERE e.alpha_id = a.id)
                """
            ).fetchone()
        )["n"]
        or 0
    )
    return {
        "candidates": candidates,
        "alphas": alphas,
        "tiers": tiers,
        "submittable": submittable,
        "sim_active": sim_active,
        "check_active": check_active,
        "check_queue": check_queue,
        "check_failed_24h": check_failed_24h,
        "dead_letter_24h": dead_letter_24h,
        "simulated_without_eval": simulated_without_eval,
    }


# ---------------------------------------------------------------------------
# timeseries


def _hour_buckets(hours: int) -> list[datetime]:
    end = utc_now().astimezone(DEFAULT_TZ).replace(minute=0, second=0, microsecond=0)
    return [end - timedelta(hours=offset) for offset in range(hours - 1, -1, -1)]


def timeseries(
    conn: sqlite3.Connection, hours: int = 24, platform_429_path: Path | None = None
) -> dict[str, Any]:
    buckets = _hour_buckets(hours)
    index = {bucket: i for i, bucket in enumerate(buckets)}
    series = [
        {
            "ts": bucket.isoformat(timespec="seconds"),
            "label": bucket.strftime("%H:00"),
            "sim_ok": 0,
            "sim_fail": 0,
            "batches": 0,
            "batch_items": 0,
            "checks": 0,
            "check_fail": 0,
            "super_ok": 0,
            "super_fail": 0,
            "candidates": 0,
            "evaluations": 0,
            "alphas_rejected": 0,
            "tier_a": 0,
            "tier_b": 0,
            "tier_c": 0,
        }
        for bucket in buckets
    ]
    since = _since_utc(hours)
    rows = conn.execute(
        "SELECT job_type, status, created_at, finished_at, payload_json FROM jobs "
        "WHERE COALESCE(finished_at, created_at) >= ?",
        (since,),
    ).fetchall()
    totals = {
        "sim_ok": 0,
        "sim_fail": 0,
        "batches": 0,
        "batch_items": 0,
        "batch_samples": 0,
        "checks": 0,
        "check_fail": 0,
        "super_ok": 0,
        "super_fail": 0,
        "candidates": 0,
        "evaluations": 0,
        "alphas_rejected": 0,
    }
    for row in rows:
        status = str(row["status"])
        # Throughput is about completions: a 5-hour simulation belongs to the
        # hour it finished, not the hour it was queued.
        stamp = row["finished_at"] if status in ("SUCCEEDED", "FAILED", "DEAD_LETTER", "CANCELLED") else row["created_at"]
        created = parse_iso(stamp)
        if created is None:
            continue
        local = created.astimezone(DEFAULT_TZ).replace(minute=0, second=0, microsecond=0)
        idx = index.get(local)
        if idx is None:
            continue
        item = series[idx]
        job_type = str(row["job_type"])
        if job_type in SIM_TYPES:
            if status == "SUCCEEDED":
                item["sim_ok"] += 1
                totals["sim_ok"] += 1
            elif status in ("FAILED", "DEAD_LETTER"):
                item["sim_fail"] += 1
                totals["sim_fail"] += 1
        if job_type == "SIMULATE_BATCH":
            item["batches"] += 1
            totals["batches"] += 1
            payload = _json_loads(row["payload_json"])
            if isinstance(payload, dict):
                size = len(payload.get("items") or [])
                if size:
                    item["batch_items"] += size
                    totals["batch_items"] += size
                    if status == "SUCCEEDED":
                        totals["batch_samples"] += 1
        elif job_type == "CHECK":
            item["checks"] += 1
            totals["checks"] += 1
            if status == "FAILED":
                item["check_fail"] += 1
                totals["check_fail"] += 1
        elif job_type == "SUPER_SIMULATE":
            if status == "SUCCEEDED":
                item["super_ok"] += 1
                totals["super_ok"] += 1
            elif status in ("FAILED", "DEAD_LETTER"):
                item["super_fail"] += 1
                totals["super_fail"] += 1

    for row in conn.execute(
        "SELECT created_at FROM expression_candidates WHERE created_at >= ?", (since,)
    ).fetchall():
        created = parse_iso(row["created_at"])
        if created is None:
            continue
        local = created.astimezone(DEFAULT_TZ).replace(minute=0, second=0, microsecond=0)
        idx = index.get(local)
        if idx is not None:
            series[idx]["candidates"] += 1
            totals["candidates"] += 1

    for row in conn.execute(
        "SELECT created_at, tier FROM evaluations WHERE created_at >= ?", (since,)
    ).fetchall():
        created = parse_iso(row["created_at"])
        if created is None:
            continue
        local = created.astimezone(DEFAULT_TZ).replace(minute=0, second=0, microsecond=0)
        idx = index.get(local)
        if idx is None:
            continue
        series[idx]["evaluations"] += 1
        totals["evaluations"] += 1
        tier = str(row["tier"] or "").upper()
        if tier in ("A", "B", "C"):
            series[idx][f"tier_{tier.lower()}"] += 1

    for row in conn.execute(
        "SELECT created_at FROM alphas WHERE status = 'REJECTED' AND created_at >= ?",
        (since,),
    ).fetchall():
        created = parse_iso(row["created_at"])
        if created is None:
            continue
        local = created.astimezone(DEFAULT_TZ).replace(minute=0, second=0, microsecond=0)
        idx = index.get(local)
        if idx is not None:
            series[idx]["alphas_rejected"] += 1
            totals["alphas_rejected"] += 1

    avg_batch_size = (
        totals["batch_items"] / totals["batch_samples"] if totals["batch_samples"] else 0.0
    )
    peak = max(
        [item["sim_ok"] + item["sim_fail"] for item in series] or [0]
    )
    platform_429_1h = 0
    if platform_429_path is not None:
        from wq_factory.platform.client import recent_platform_429

        platform_429_1h = recent_platform_429(3600.0, platform_429_path)
    return {
        "hours": series,
        "totals": totals,
        "avg_batch_size": round(avg_batch_size, 1),
        "peak": peak,
        "platform_429_1h": platform_429_1h,
    }


# ---------------------------------------------------------------------------
# research


def research(conn: sqlite3.Connection, *, note_limit: int = 12, candidate_limit: int = 16) -> dict[str, Any]:
    direction = _dict(
        conn.execute(
            "SELECT * FROM directions WHERE status = 'ACTIVE' "
            "ORDER BY COALESCE(started_at, created_at) DESC LIMIT 1"
        ).fetchone()
    )
    if direction:
        direction["started_at_cst"] = cst(direction.get("started_at"), "%m-%d %H:%M")
        direction["updated_at_cst"] = cst(direction.get("updated_at"), "%m-%d %H:%M")
        direction["thesis"] = _truncate(direction.get("thesis"), 520)

    candidate_status = {
        str(row["status"]): int(row["n"])
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM expression_candidates GROUP BY status"
        ).fetchall()
    }
    source_rows = conn.execute(
        "SELECT source, status, COUNT(*) AS n FROM expression_candidates "
        "GROUP BY source, status"
    ).fetchall()
    sources: dict[str, dict[str, int]] = {}
    for row in source_rows:
        raw = str(row["source"] or "unknown")
        group = "repair" if raw.startswith("repair") else raw
        sources.setdefault(group, {})
        sources[group][str(row["status"])] = sources[group].get(str(row["status"]), 0) + int(
            row["n"]
        )
    source_list = []
    for name, statuses in sources.items():
        source_list.append(
            {
                "source": name,
                "total": sum(statuses.values()),
                "statuses": statuses,
            }
        )
    source_list.sort(key=lambda item: item["total"], reverse=True)

    candidates = []
    for row in conn.execute(
        """
        SELECT id, source, dataset_id, dataset_ids, region, delay, universe, expression,
               hypothesis, priority, status, alpha_id, created_at, updated_at
        FROM expression_candidates
        ORDER BY created_at DESC
        LIMIT ?
        """,
        (candidate_limit,),
    ).fetchall():
        item = _dict(row) or {}
        item["created_at_cst"] = cst(item.get("created_at"), "%m-%d %H:%M")
        item["updated_at_cst"] = cst(item.get("updated_at"), "%m-%d %H:%M")
        item["expression"] = _truncate(item.get("expression"), 150)
        item["hypothesis"] = _truncate(item.get("hypothesis"), 160)
        item["source_group"] = (
            "repair" if str(item.get("source") or "").startswith("repair") else item.get("source")
        )
        candidates.append(item)

    notes = []
    for row in conn.execute(
        """
        SELECT id, dataset_id, region, delay, universe, worker, cycle_count,
               summary, open_questions, best_sharpe, best_fitness, created_at, updated_at
        FROM research_notes
        ORDER BY updated_at DESC
        LIMIT ?
        """,
        (note_limit,),
    ).fetchall():
        item = _dict(row) or {}
        questions = _json_loads(item.get("open_questions"))
        item["open_questions_count"] = len(questions) if isinstance(questions, list) else 0
        item["summary"] = _truncate(item.get("summary"), 260)
        item["updated_at_cst"] = cst(item.get("updated_at"), "%m-%d %H:%M")
        notes.append(item)

    activity = {
        "last_candidate_at": cst(
            (
                conn.execute("SELECT MAX(created_at) AS t FROM expression_candidates").fetchone()
            )["t"],
            "%m-%d %H:%M",
        ),
        "last_note_at": cst(
            (conn.execute("SELECT MAX(updated_at) AS t FROM research_notes").fetchone())["t"],
            "%m-%d %H:%M",
        ),
        "workers": sorted(
            {
                str(row["worker"])
                for row in conn.execute(
                    "SELECT DISTINCT worker FROM research_notes WHERE worker IS NOT NULL"
                ).fetchall()
            }
        ),
    }
    return {
        "direction": direction,
        "candidate_status": candidate_status,
        "sources": source_list[:6],
        "candidates": candidates,
        "notes": notes,
        "activity": activity,
    }


# ---------------------------------------------------------------------------
# superalpha


def _parse_super_result(value: Any) -> dict[str, Any]:
    payload = _json_loads(value)
    if not isinstance(payload, dict):
        return {}
    reason = str(payload.get("reason") or "") or _truncate(payload.get("body"), 160)
    return {
        "status": payload.get("status") or "",
        "reason": _truncate(reason, 240),
    }


def superalpha(conn: sqlite3.Connection) -> dict[str, Any]:
    variant_counts = {
        str(row["status"]): int(row["n"])
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM superalpha_variants GROUP BY status"
        ).fetchall()
    }
    ready = []
    for row in conn.execute(
        """
        SELECT id, alpha_id, region, delay, universe, selection, combo, score, status,
               reason, source, updated_at
        FROM superalpha_variants
        WHERE status = 'READY'
        ORDER BY score DESC
        LIMIT 5
        """
    ).fetchall():
        item = _dict(row) or {}
        item["selection"] = _truncate(item.get("selection"), 110)
        item["combo"] = _truncate(item.get("combo"), 60)
        item["reason"] = _truncate(item.get("reason"), 90)
        item["updated_at_cst"] = cst(item.get("updated_at"), "%m-%d %H:%M")
        ready.append(item)

    recent_variants = []
    for row in conn.execute(
        """
        SELECT id, alpha_id, region, universe, selection, combo, score, status, reason,
               source, created_at, updated_at
        FROM superalpha_variants
        ORDER BY updated_at DESC
        LIMIT 12
        """
    ).fetchall():
        item = _dict(row) or {}
        item["selection"] = _truncate(item.get("selection"), 90)
        item["combo"] = _truncate(item.get("combo"), 50)
        item["reason"] = _truncate(item.get("reason"), 120)
        item["updated_at_cst"] = cst(item.get("updated_at"), "%m-%d %H:%M")
        recent_variants.append(item)

    active = []
    for row in conn.execute(
        """
        SELECT id, platform_alpha_id, selection, combo, status, sharpe, fitness,
               turnover, returns, drawdown, submitted_at, updated_at
        FROM superalphas
        WHERE status = 'ACTIVE'
        ORDER BY updated_at DESC
        LIMIT 8
        """
    ).fetchall():
        item = _dict(row) or {}
        item["selection"] = _truncate(item.get("selection"), 100)
        item["combo"] = _truncate(item.get("combo"), 50)
        item["submitted_at_cst"] = cst(item.get("submitted_at"), "%m-%d %H:%M")
        active.append(item)

    submit_attempts = []
    for row in conn.execute(
        """
        SELECT id, status, result_json, error_message, created_at, finished_at
        FROM jobs WHERE job_type = 'SUPER_SUBMIT'
        ORDER BY created_at DESC LIMIT 8
        """
    ).fetchall():
        item = _dict(row) or {}
        parsed = _parse_super_result(item.pop("result_json", None))
        item["result_status"] = parsed.get("status", "")
        item["reason"] = parsed.get("reason") or _truncate(item.get("error_message"), 200)
        item["created_at_cst"] = cst(item.get("created_at"), "%m-%d %H:%M")
        submit_attempts.append(item)

    today_start = (
        utc_now()
        .astimezone(DEFAULT_TZ)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc)
        .isoformat(timespec="seconds")
    )
    today_rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM jobs "
        "WHERE job_type = 'SUPER_SIMULATE' AND created_at >= ? GROUP BY status",
        (today_start,),
    ).fetchall()
    today_counts = {str(row["status"]): int(row["n"]) for row in today_rows}
    today = {
        "succeeded": today_counts.get("SUCCEEDED", 0),
        "failed": today_counts.get("FAILED", 0) + today_counts.get("DEAD_LETTER", 0),
        "queued": today_counts.get("QUEUED", 0),
        "running": today_counts.get("RUNNING", 0)
        + today_counts.get("WAITING_PLATFORM", 0)
        + today_counts.get("RETRY", 0),
    }

    active_count = int(
        (
            conn.execute(
                "SELECT COUNT(*) AS n FROM superalphas WHERE status = 'ACTIVE'"
            ).fetchone()
        )["n"]
        or 0
    )
    return {
        "variant_counts": variant_counts,
        "ready": ready,
        "recent_variants": recent_variants,
        "active": active,
        "submit_attempts": submit_attempts,
        "today": today,
        "active_count": active_count,
    }


# ---------------------------------------------------------------------------
# submission


def _candidate_rows(conn: sqlite3.Connection, limit: int = 5) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        WITH latest AS (
            SELECT e.*, ROW_NUMBER() OVER (
                PARTITION BY e.alpha_id ORDER BY e.created_at DESC, e.id DESC
            ) AS rn
            FROM evaluations e
        )
        SELECT a.id AS local_alpha_id, a.platform_alpha_id, a.expression, a.pool,
               e.tier, e.quality_score, e.sharpe, e.fitness, e.turnover,
               e.created_at AS evaluated_at,
               (SELECT c.dataset_id FROM expression_candidates c
                WHERE c.alpha_id = a.id LIMIT 1) AS dataset_id,
               (SELECT c.source FROM expression_candidates c
                WHERE c.alpha_id = a.id LIMIT 1) AS source
        FROM latest e
        JOIN alphas a ON a.id = e.alpha_id
        WHERE e.rn = 1
          AND e.tier IN ('A', 'B')
          AND e.hard_gate = 'PASS'
          AND a.status = 'EVALUATED'
          AND a.platform_alpha_id IS NOT NULL
          AND a.id NOT IN (
              SELECT alpha_id FROM submissions WHERE status IN ('SUBMITTED', 'SUBMITTING')
          )
        ORDER BY CASE e.tier WHEN 'A' THEN 0 ELSE 1 END, e.quality_score DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    result = []
    for row in rows:
        item = _dict(row) or {}
        item["expression"] = _truncate(item.get("expression"), 120)
        item["evaluated_at_cst"] = cst(item.get("evaluated_at"), "%m-%d %H:%M")
        result.append(item)
    return result


def superalpha_daily_count(conn: sqlite3.Connection, config: Config) -> int:
    """SuperAlpha submissions made on the current BRAIN day (03:00 ET roll)."""
    from zoneinfo import ZoneInfo

    platform_tz = ZoneInfo(str(config.get("superalpha.daily_reset_tz", "America/New_York")))
    reset_hour = int(config.get("superalpha.daily_reset_hour", 0))
    now = datetime.now(platform_tz)
    if now.hour < reset_hour:
        now -= timedelta(days=1)
    today = now.strftime("%Y-%m-%d")
    count = 0
    for row in conn.execute(
        "SELECT submitted_at FROM superalphas WHERE submitted_at IS NOT NULL"
    ).fetchall():
        parsed = parse_iso(row["submitted_at"])
        if parsed is not None and parsed.astimezone(platform_tz).strftime("%Y-%m-%d") == today:
            count += 1
    return count


def submission(conn: sqlite3.Connection, config: Config) -> dict[str, Any]:
    counts = {"A": 0, "B": 0, "total": 0}
    cycle: dict[str, Any] = {}
    cutoff_reached = None
    try:
        from wq_factory.policies import quota
        from wq_factory.policies.submission import daily_counts

        counts = daily_counts(config)
        cycle = quota.status(config)
        cutoff_reached = bool(cycle.get("cutoff_reached"))
    except Exception:  # noqa: BLE001 - dashboard must never fail on this
        pass

    recent = []
    for row in conn.execute(
        """
        SELECT id, alpha_id, platform_alpha_id, tier, status, submitted_at,
               reject_reason, created_at, updated_at
        FROM submissions
        ORDER BY created_at DESC
        LIMIT 12
        """
    ).fetchall():
        item = _dict(row) or {}
        item["submitted_at_cst"] = cst(item.get("submitted_at"), "%m-%d %H:%M")
        item["created_at_cst"] = cst(item.get("created_at"), "%m-%d %H:%M")
        item["reject_reason"] = _truncate(item.get("reject_reason"), 180)
        recent.append(item)

    by_status = {
        str(row["status"]): int(row["n"])
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM submissions GROUP BY status"
        ).fetchall()
    }

    # SuperAlpha has its own daily cap and submission log. It resets on the
    # platform day (America/New_York by default), not the local quota cycle.
    from zoneinfo import ZoneInfo

    platform_tz = ZoneInfo(str(config.get("superalpha.daily_reset_tz", "America/New_York")))
    reset_hour = int(config.get("superalpha.daily_reset_hour", 0))
    platform_now = datetime.now(platform_tz)
    if platform_now.hour < reset_hour:
        platform_now -= timedelta(days=1)
    platform_day = platform_now.strftime("%Y-%m-%d")
    super_total = superalpha_daily_count(conn, config)
    super_active = int(
        (
            conn.execute(
                "SELECT COUNT(*) AS n FROM superalphas WHERE status = 'ACTIVE'"
            ).fetchone()
        )["n"]
        or 0
    )
    super_ready = []
    for row in conn.execute(
        """
        SELECT alpha_id, region, universe, selection, combo, score
        FROM superalpha_variants
        WHERE status = 'READY'
        ORDER BY score DESC
        LIMIT 3
        """
    ).fetchall():
        item = _dict(row) or {}
        item["selection"] = _truncate(item.get("selection"), 90)
        item["combo"] = _truncate(item.get("combo"), 50)
        super_ready.append(item)
    super_recent = []
    for row in conn.execute(
        "SELECT id, status, result_json, error_message, created_at FROM jobs "
        "WHERE job_type = 'SUPER_SUBMIT' ORDER BY created_at DESC LIMIT 5"
    ).fetchall():
        item = _dict(row) or {}
        parsed = _parse_super_result(item.pop("result_json", None))
        item["result_status"] = parsed.get("status", "")
        item["reason"] = parsed.get("reason") or _truncate(item.get("error_message"), 160)
        item["created_at_cst"] = cst(item.get("created_at"), "%m-%d %H:%M")
        item["_sort_at"] = item.get("created_at") or ""
        super_recent.append(item)
    # A submission made outside a SUPER_SUBMIT job (manual/CLI) still needs to
    # appear in the recent feed; merge the actual submission timestamps, but
    # do not duplicate a submission the job feed already shows.
    job_submitted = [
        parsed.timestamp()
        for item in super_recent
        if item.get("result_status") == "submitted"
        for parsed in [parse_iso(item.get("created_at") or item.get("_sort_at"))]
        if parsed is not None
    ]
    for row in conn.execute(
        "SELECT platform_alpha_id, submitted_at FROM superalphas "
        "WHERE submitted_at IS NOT NULL ORDER BY submitted_at DESC LIMIT 5"
    ).fetchall():
        submitted_at = parse_iso(row["submitted_at"])
        if submitted_at is not None and any(
            abs(submitted_at.timestamp() - job_ts) <= 600 for job_ts in job_submitted
        ):
            continue
        super_recent.append(
            {
                "id": row["platform_alpha_id"],
                "status": "SUBMITTED",
                "result_status": "submitted",
                "reason": "",
                "created_at_cst": cst(row["submitted_at"], "%m-%d %H:%M"),
                "_sort_at": row["submitted_at"] or "",
            }
        )
    def _recent_key(item: dict[str, Any]) -> float:
        parsed = parse_iso(item.get("_sort_at"))
        return parsed.timestamp() if parsed is not None else 0.0

    super_recent.sort(key=_recent_key, reverse=True)
    for item in super_recent:
        item.pop("_sort_at", None)
    super_recent = super_recent[:5]

    return {
        "counts": counts,
        "daily_min": int(config.get("submission.daily_min", 1)),
        "daily_max": int(config.get("submission.daily_max", 4)),
        "auto_submit": bool(config.get("submission.auto_submit", True)),
        "cutoff_reached": cutoff_reached,
        "cutoff_at_cst": cst(cycle.get("cutoff_at"), "%m-%d %H:%M"),
        "cycle_end_cst": cst(cycle.get("cycle_end"), "%m-%d %H:%M"),
        "seconds_to_reset": cycle.get("seconds_to_reset"),
        "candidates": _candidate_rows(conn),
        "recent": recent,
        "by_status": by_status,
        "superalpha": {
            "total": super_total,
            "daily_max": int(config.get("superalpha.daily_max", 1)),
            "auto_submit": bool(config.get("superalpha.auto_submit", True)),
            "enabled": bool(config.get("superalpha.enabled", True)),
            "active_count": super_active,
            "platform_day": platform_day,
            "ready": super_ready,
            "recent": super_recent,
        },
    }


# ---------------------------------------------------------------------------
# normal alphas


def _alpha_row(row: sqlite3.Row) -> dict[str, Any]:
    item = _dict(row) or {}
    item["expression_key"] = " ".join(str(item.get("expression") or "").split())
    item["expression"] = _truncate(item.get("expression"), 220)
    if not item.get("dataset_id"):
        datasets = _json_loads(item.get("dataset_ids"))
        if isinstance(datasets, list) and datasets:
            item["dataset_id"] = str(datasets[0])
    item["reason"] = _truncate(item.get("reason"), 180)
    item["evaluated_at_cst"] = cst(item.get("evaluated_at"), "%m-%d %H:%M")
    tier = str(item.get("tier") or "").upper()
    alpha_status = str(item.get("alpha_status") or "").upper()
    submission_status = str(item.get("submission_status") or "").upper()
    item["eligible"] = bool(
        tier in ("A", "B")
        and str(item.get("hard_gate") or "").upper() == "PASS"
        and alpha_status == "EVALUATED"
        and item.get("platform_alpha_id")
        and submission_status not in ("SUBMITTED", "SUBMITTING")
    )
    return item


def _dedupe_expressions(
    rows: Iterable[dict[str, Any]], limit: int, *, dedupe_metrics: bool = False
) -> list[dict[str, Any]]:
    seen: set[str] = set()
    seen_metrics: set[tuple[Any, ...]] = set()
    result: list[dict[str, Any]] = []
    for item in rows:
        key = str(
            item.get("expression_key")
            or item.get("expression")
            or item.get("expression_hash")
            or item.get("id")
        )
        if key in seen:
            continue
        if dedupe_metrics and item.get("sharpe") is not None:
            metric_key = (
                round(num_float(item.get("sharpe")), 2),
                round(num_float(item.get("fitness")), 2),
                round(num_float(item.get("turnover")), 3),
            )
            if metric_key in seen_metrics:
                continue
            seen_metrics.add(metric_key)
        seen.add(key)
        result.append(item)
        if len(result) >= limit:
            break
    return result


def num_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


ALPHA_SELECT = """
    WITH latest AS (
        SELECT e.*, ROW_NUMBER() OVER (
            PARTITION BY e.alpha_id ORDER BY e.created_at DESC, e.id DESC
        ) AS rn
        FROM evaluations e
    )
    SELECT a.id, a.platform_alpha_id, a.status AS alpha_status, a.pool, a.expression,
           a.expression_hash, a.tier AS alpha_tier, a.quality_score AS alpha_quality,
           e.tier, e.hard_gate, e.quality_score, e.sharpe, e.fitness, e.turnover,
           e.returns, e.decision, e.reason, e.created_at AS evaluated_at,
           (SELECT c.dataset_id FROM expression_candidates c
            WHERE c.alpha_id = a.id LIMIT 1) AS dataset_id,
           (SELECT c.dataset_ids FROM expression_candidates c
            WHERE c.alpha_id = a.id LIMIT 1) AS dataset_ids,
           (SELECT c.region FROM expression_candidates c
            WHERE c.alpha_id = a.id LIMIT 1) AS region,
           (SELECT c.universe FROM expression_candidates c
            WHERE c.alpha_id = a.id LIMIT 1) AS universe,
           (SELECT s.status FROM submissions s
            WHERE s.alpha_id = a.id ORDER BY s.created_at DESC LIMIT 1) AS submission_status
    FROM latest e
    JOIN alphas a ON a.id = e.alpha_id
    WHERE e.rn = 1
"""


def alpha_panel(conn: sqlite3.Connection) -> dict[str, Any]:
    tier_counts = {
        str(row["tier"] or "UNKNOWN"): int(row["n"])
        for row in conn.execute(
            """
            WITH latest AS (
                SELECT tier, ROW_NUMBER() OVER (
                    PARTITION BY alpha_id ORDER BY created_at DESC, id DESC
                ) AS rn
                FROM evaluations
            )
            SELECT tier, COUNT(*) AS n FROM latest WHERE rn = 1 GROUP BY tier
            """
        ).fetchall()
    }
    alpha_status = {
        str(row["status"]): int(row["n"])
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM alphas GROUP BY status").fetchall()
    }

    compliant_rows = [
        _alpha_row(row)
        for row in conn.execute(
            ALPHA_SELECT
            + """
            AND e.tier IN ('A', 'B')
            AND e.hard_gate = 'PASS'
            ORDER BY CASE e.tier WHEN 'A' THEN 0 ELSE 1 END,
                     e.quality_score DESC, e.created_at DESC
            LIMIT 40
            """
        ).fetchall()
    ]
    compliant = _dedupe_expressions(compliant_rows, 8)

    top_rows = [
        _alpha_row(row)
        for row in conn.execute(
            ALPHA_SELECT
            + """
            AND e.quality_score IS NOT NULL
            ORDER BY e.sharpe DESC, e.fitness DESC, e.quality_score DESC
            LIMIT 40
            """
        ).fetchall()
    ]
    top = _dedupe_expressions(top_rows, 6, dedupe_metrics=True)

    check_rows = [
        _alpha_row(row)
        for row in conn.execute(
            """
            SELECT a.id, a.platform_alpha_id, a.status AS alpha_status, a.pool, a.expression,
                   a.expression_hash, a.tier AS alpha_tier, a.quality_score AS alpha_quality,
                   e.tier, e.hard_gate, e.quality_score, e.sharpe, e.fitness, e.turnover,
                   e.returns, e.decision, e.reason, e.created_at AS evaluated_at,
                   (SELECT c.dataset_id FROM expression_candidates c
                    WHERE c.alpha_id = a.id LIMIT 1) AS dataset_id,
                   (SELECT c.dataset_ids FROM expression_candidates c
                    WHERE c.alpha_id = a.id LIMIT 1) AS dataset_ids,
                   (SELECT c.region FROM expression_candidates c
                    WHERE c.alpha_id = a.id LIMIT 1) AS region,
                   (SELECT c.universe FROM expression_candidates c
                    WHERE c.alpha_id = a.id LIMIT 1) AS universe,
                   (SELECT s.status FROM submissions s
                    WHERE s.alpha_id = a.id ORDER BY s.created_at DESC LIMIT 1) AS submission_status
            FROM alphas a
            LEFT JOIN evaluations e ON e.id = (
                SELECT e2.id FROM evaluations e2
                WHERE e2.alpha_id = a.id
                ORDER BY e2.created_at DESC, e2.id DESC LIMIT 1
            )
            JOIN local_checks lc ON lc.alpha_id = a.id AND lc.passed = 1
            WHERE a.platform_alpha_id IS NOT NULL
              AND (a.status = 'SIMULATED' OR e.tier = 'PENDING')
              AND COALESCE(e.hard_gate, 'PENDING') <> 'FAIL'
            ORDER BY COALESCE(e.quality_score, 0) DESC,
                     COALESCE(e.sharpe, 0) DESC,
                     a.updated_at DESC
            LIMIT 20
            """
        ).fetchall()
    ]
    check_pool = _dedupe_expressions(check_rows, 8)

    check_pool_total = int(
        (
            conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM alphas a
                LEFT JOIN evaluations e ON e.id = (
                    SELECT e2.id FROM evaluations e2
                    WHERE e2.alpha_id = a.id
                    ORDER BY e2.created_at DESC, e2.id DESC LIMIT 1
                )
                JOIN local_checks lc ON lc.alpha_id = a.id AND lc.passed = 1
                WHERE a.platform_alpha_id IS NOT NULL
                  AND (a.status = 'SIMULATED' OR e.tier = 'PENDING')
                  AND COALESCE(e.hard_gate, 'PENDING') <> 'FAIL'
                """
            ).fetchone()
        )["n"]
        or 0
    )

    eligible_count = int(
        (
            conn.execute(
                """
                WITH latest AS (
                    SELECT e.*, ROW_NUMBER() OVER (
                        PARTITION BY e.alpha_id ORDER BY e.created_at DESC, e.id DESC
                    ) AS rn
                    FROM evaluations e
                )
                SELECT COUNT(*) AS n
                FROM latest e
                JOIN alphas a ON a.id = e.alpha_id
                WHERE e.rn = 1
                  AND e.tier IN ('A', 'B')
                  AND e.hard_gate = 'PASS'
                  AND a.status = 'EVALUATED'
                  AND a.platform_alpha_id IS NOT NULL
                  AND a.id NOT IN (
                      SELECT alpha_id FROM submissions
                      WHERE status IN ('SUBMITTED', 'SUBMITTING')
                  )
                """
            ).fetchone()
        )["n"]
        or 0
    )

    submitted_count = int(
        (
            conn.execute(
                "SELECT COUNT(*) AS n FROM submissions WHERE status = 'SUBMITTED'"
            ).fetchone()
        )["n"]
        or 0
    )

    eligible_list = [
        _alpha_row(row)
        for row in conn.execute(
            ALPHA_SELECT
            + """
            AND e.tier IN ('A', 'B')
            AND e.hard_gate = 'PASS'
            AND a.status = 'EVALUATED'
            AND a.platform_alpha_id IS NOT NULL
            AND a.id NOT IN (
                SELECT alpha_id FROM submissions WHERE status IN ('SUBMITTED', 'SUBMITTING')
            )
            ORDER BY CASE e.tier WHEN 'A' THEN 0 ELSE 1 END,
                     e.quality_score DESC, e.created_at DESC
            LIMIT 20
            """
        ).fetchall()
    ]

    return {
        "counts": {
            "tiers": tier_counts,
            "alpha_status": alpha_status,
            "compliant": len(compliant),
            "eligible": eligible_count,
            "submitted": submitted_count,
            "check_pool": check_pool_total,
        },
        "eligible_list": eligible_list,
        "check_pool": check_pool,
        "top": top,
        "compliant": compliant,
    }


# ---------------------------------------------------------------------------
# quota / operational


def quota_latest(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT limit_value, remaining, reset_seconds, source, captured_at "
        "FROM quota_snapshots ORDER BY id DESC LIMIT 1"
    ).fetchone()
    item = _dict(row)
    if not item:
        return None
    item["captured_at_cst"] = cst(item.get("captured_at"), "%m-%d %H:%M:%S")
    captured = parse_iso(item.get("captured_at"))
    reset_seconds = item.get("reset_seconds")
    if captured is not None and reset_seconds is not None:
        try:
            reset_at = captured + timedelta(seconds=int(reset_seconds))
        except (TypeError, ValueError):
            reset_at = None
        if reset_at is not None:
            item["reset_at_cst"] = reset_at.astimezone(DEFAULT_TZ).strftime("%m-%d %H:%M")
            item["seconds_to_reset"] = max(
                0, int((reset_at - utc_now()).total_seconds())
            )
            item["age_seconds"] = max(
                0, int((utc_now() - captured).total_seconds())
            )
    return item


def dead_letters(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, job_type, status, error_message, attempt, max_attempts, created_at, finished_at
        FROM jobs WHERE status = 'DEAD_LETTER'
        ORDER BY created_at DESC LIMIT ?
        """,
        (limit,),
    ).fetchall()
    result = []
    for row in rows:
        item = _dict(row) or {}
        item["created_at_cst"] = cst(item.get("created_at"), "%m-%d %H:%M")
        item["error_message"] = _truncate(item.get("error_message"), 200)
        result.append(item)
    return result


def agent_states(config: Config) -> list[dict[str, Any]]:
    """Live agent heartbeats only.

    Orphan files from dead processes are deleted, so the health panel does not
    accumulate one row per restart or per 30-minute doctor run.
    """
    states = read_agent_states(config, live_only=True, cleanup=True)
    for state in states:
        state["started_at_cst"] = cst(state.get("started_at"), "%m-%d %H:%M:%S")
        state["updated_at_cst"] = cst(state.get("updated_at"), "%m-%d %H:%M:%S")
    return states


def storage(config: Config) -> dict[str, Any]:
    db_size = config.db_path.stat().st_size if config.db_path.exists() else 0
    cache_size = 0
    cache_dir = config.data_dir / "cache"
    if cache_dir.exists():
        for path in cache_dir.rglob("*"):
            if path.is_file():
                try:
                    cache_size += path.stat().st_size
                except OSError:
                    pass
    try:
        usage = shutil.disk_usage(config.root)
        disk = {
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
            "percent": round(usage.used / usage.total * 100, 1) if usage.total else 0,
        }
    except OSError:
        disk = {}
    return {"db_size": db_size, "cache_size": cache_size, "disk": disk}


def _user_unit_journal(lines: int) -> list[str] | None:
    """Read the per-user wq-factory unit log, if that unit exists."""
    try:
        result = subprocess.run(
            ["journalctl", "--user", "-u", "wq-factory", "-n", str(lines),
             "--no-pager", "-o", "cat"],
            capture_output=True,
            text=True,
            timeout=12,
        )
    except Exception:  # noqa: BLE001
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.splitlines()
    return raw or None


def _system_unit_journal(lines: int) -> list[str]:
    """Read the system-wide wq-factory unit log (cloud deployment)."""
    try:
        result = subprocess.run(
            ["journalctl", "-u", "wq-factory", "-n", str(lines), "--no-pager", "-o", "cat"],
            capture_output=True,
            text=True,
            timeout=12,
        )
        return result.stdout.splitlines()
    except Exception:  # noqa: BLE001
        return []


def _log_file_tail(config: Config, lines: int) -> list[str]:
    """Tail data/logs/wq.log, used when no journald entry is available."""
    candidates = [config.log_dir / "wq.log"] + sorted(
        config.log_dir.glob("wq.log.*"), reverse=True
    )
    for path in candidates:
        try:
            if not path.is_file() or path.stat().st_size == 0:
                continue
            with path.open("rb") as handle:
                handle.seek(0, 2)
                size = handle.tell()
                # Read a bounded tail rather than the whole (rotated) file.
                span = min(size, 512 * 1024)
                handle.seek(size - span)
                data = handle.read().decode("utf-8", errors="replace")
            tail = [line for line in data.splitlines() if line.strip()]
            if tail:
                return tail[-lines:]
        except OSError:
            continue
    return []


def journal(config: Config, lines: int = 100, filter_name: str = "all") -> dict[str, Any]:
    lines = max(10, min(int(lines or 100), 500))
    error = ""
    # The project runs as a user unit on a laptop and as a system unit on the
    # cloud VM. User unit first, then system unit, then the log file itself.
    raw = _user_unit_journal(lines) or _system_unit_journal(lines)
    if not raw:
        raw = _log_file_tail(config, lines)
        if not raw:
            error = "no journald entries and no readable log file"

    key = str(filter_name or "all").lower()
    patterns = {
        "error": ("error", "traceback", "exception", "critical", "dead_letter"),
        "429": ("429", "rate limit", "ratelimit"),
        "super": ("superalpha", "super_", "super "),
        "research": ("research", "brief", "repair", "explorer", "candidate"),
    }
    if key in patterns:
        needles = patterns[key]
        raw = [
            line
            for line in raw
            if any(needle in line.lower() for needle in needles)
        ]
    return {
        "lines": raw,
        "count": len(raw),
        "filter": key,
        "error": error,
        "generated_at_cst": cst(utc_now(), "%Y-%m-%d %H:%M:%S"),
    }


def latest_issues(config: Config) -> dict[str, Any]:
    """Health check + local storage facts, cached by the HTTP layer."""
    from wq_factory.health import health_check

    try:
        result = health_check(config, use_agent=False, fix=False)
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "unknown",
            "error": str(exc),
            "issues": [],
            "facts": {},
            "storage": storage(config),
            "agents": agent_states(config),
            "dead_letters": [],
        }

    issues = []
    for issue in result.get("issues") or []:
        item = dict(issue)
        code = str(item.get("code") or "")
        if code == "check_failures":
            item["historical"] = True
            item["note"] = "历史累计告警，不代表当前故障"
        issues.append(item)
    issues.sort(
        key=lambda item: {"critical": 0, "warning": 1, "info": 2}.get(
            str(item.get("severity")), 3
        )
    )
    result = dict(result)
    result["issues"] = issues
    result["storage"] = storage(config)
    result["agents"] = agent_states(config)
    try:
        with connect_ro(config.db_path) as conn:
            result["dead_letters"] = dead_letters(conn, limit=6)
    except sqlite3.Error:
        result["dead_letters"] = []
    return result
