"""Daily submission policy."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict
from ..expressions.hash import normalize_expression
from ..platform.cache import read_cache, write_cache
from ..platform.client import PlatformClient
from ..research.history import expression_family
from ..logging import get_logger
from ..utils.time import local_now, parse_iso, utc_now
from . import quota

logger = get_logger("policies.submission")

_OPERATOR_CACHE: dict[str, set[str]] = {}


def _operator_names(config: Config) -> set[str]:
    key = str(config.root)
    if key not in _OPERATOR_CACHE:
        try:
            _OPERATOR_CACHE[key] = {
                str(item.get("name"))
                for item in PlatformClient.from_config(config).get_operators()
                if item.get("name")
            }
        except Exception:  # noqa: BLE001
            _OPERATOR_CACHE[key] = set()
    return _OPERATOR_CACHE[key]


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


def attempt_counts(config: Config, now: datetime | None = None) -> int:
    """Submission attempts that actually reached the platform today.

    Pre-screen rejections never hit ``POST /submit``; counting them burned the
    whole daily budget on locally blocked candidates and left the regular slot
    with no attempts by mid-day. Only rows with a ``submitted_at`` (or an
    in-flight SUBMITTING row) count.
    """
    now = now or local_now().astimezone()
    start = quota.cycle_start(config, now)
    end = quota.next_reset(config, now)
    total = 0
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT created_at, status, submitted_at, reject_reason FROM submissions "
            "WHERE status IN ('SUBMITTED','SUBMITTING','REJECTED')"
        ).fetchall()
    for row in rows:
        reason = str(row["reject_reason"] or "").lower()
        if (
            row["status"] == "REJECTED"
            and row["submitted_at"] is None
            and not reason.startswith("submission blocked")
        ):
            # Local pre-screen / gate failure, not a platform attempt. A
            # "submission blocked:" row did reach POST /submit and counts.
            continue
        created = parse_iso(row["created_at"])
        if created is not None and start <= created < end:
            total += 1
    return total


def can_submit(config: Config, tier: str) -> tuple[bool, str]:
    if not bool(config.get("submission.auto_submit", True)):
        return False, "auto_submit is disabled"
    max_attempts = int(config.get("submission.max_attempts_per_day", 12))
    if max_attempts > 0 and attempt_counts(config) >= max_attempts:
        return False, f"daily submission attempt limit reached ({max_attempts})"
    counts = daily_counts(config)
    daily_max = int(config.get("submission.daily_max", 4))
    if counts["total"] >= daily_max:
        return False, f"daily submission limit reached ({daily_max})"
    if tier == "B":
        tier_b_max = int(config.get("submission.tier_b_max_per_day", 1))
        if counts["B"] >= tier_b_max:
            return False, f"tier B daily limit reached ({tier_b_max})"
    return True, "ok"



def _submitted_families(config: Config, operators: set[str]) -> set[str]:
    """Families already in the platform self-correlation pool.

    Local submissions are always included. The platform list is cached for a
    day because the submitted pool changes slowly and the endpoint is slow.
    """
    families: set[str] = set()
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT a.expression FROM submissions s JOIN alphas a ON a.id = s.alpha_id "
            "WHERE s.status IN ('SUBMITTED','SUBMITTING')"
        ).fetchall()
    for row in rows:
        expression = str(row["expression"] or "")
        families.add(
            expression_family(expression, operators)
            if operators
            else normalize_expression(expression)
        )
    cache_dir = config.data_dir / "cache"
    ttl = float(config.get("submission.family_cache_ttl_seconds", 86400))
    cached = read_cache(cache_dir, "submitted_families.json", ttl)
    if cached is None:
        remote: set[str] = set()
        try:
            client = PlatformClient.from_config(config)
            for alpha in client.get_submitted_alphas():
                code = str((alpha.get("regular") or {}).get("code") or "")
                if code:
                    remote.add(
                        expression_family(code, operators)
                        if operators
                        else normalize_expression(code)
                    )
            write_cache(cache_dir, "submitted_families.json", sorted(remote))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Submitted family refresh failed: %s", exc)
        cached = sorted(remote)
    families.update(str(item) for item in cached or [])
    return families


def select_candidates(
    config: Config, limit: int = 5, *, strict_family: bool = True
) -> list[dict[str, Any]]:
    query = """
        WITH latest AS (
            SELECT e.*,
                   ROW_NUMBER() OVER (PARTITION BY e.alpha_id ORDER BY e.created_at DESC, e.id DESC) AS rn
            FROM evaluations e
        )
        SELECT a.id AS local_alpha_id, a.platform_alpha_id, a.expression, a.direction_id,
               a.pool, e.tier, e.quality_score, e.sharpe, e.fitness, e.turnover,
               json_extract(a.settings_json, '$.region') AS region,
               e.theme_json, e.theme_multiplier,
               e.created_at AS evaluated_at,
               (SELECT c.dataset_id FROM expression_candidates c
                WHERE c.alpha_id = a.id LIMIT 1) AS dataset_id
        FROM latest e
        JOIN alphas a ON a.id = e.alpha_id
        WHERE e.rn = 1
          AND e.tier IN ('A', 'B')
          AND e.hard_gate = 'PASS'
          AND a.status = 'EVALUATED'
          AND a.platform_alpha_id IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM expression_candidates c WHERE c.alpha_id = a.id
          )
          AND a.id NOT IN (
              SELECT alpha_id FROM submissions WHERE status IN ('SUBMITTED','SUBMITTING')
          )
          AND NOT EXISTS (
              SELECT 1 FROM submissions r
              WHERE r.alpha_id = a.id
                AND r.status = 'REJECTED'
                AND r.updated_at >= ?
          )
        ORDER BY CASE json_extract(a.settings_json, '$.region')
                   WHEN 'ASI' THEN 0 WHEN 'GLB' THEN 0 ELSE 2 END,
                 CASE e.tier WHEN 'A' THEN 0 ELSE 1 END,
                 CASE WHEN COALESCE(e.theme_multiplier, 1.0) > 1.0 THEN 0 ELSE 1 END,
                 e.quality_score DESC
        LIMIT ?
    """
    operators = _operator_names(config)
    submitted_families = (
        _submitted_families(config, operators)
        if strict_family
        and bool(config.get("submission.exclude_submitted_families", True))
        else set()
    )
    submitted_datasets_today: dict[str, int] = {}
    with connection(config) as conn:
        cooldown_hours = float(
            config.get("submission.retry_cooldown_hours", 24)
        )
        rejected_after = (
            utc_now() - timedelta(hours=max(0.0, cooldown_hours))
        ).isoformat(timespec="seconds")
        rows = conn.execute(
            query, (rejected_after, max(limit * 10, 50))
        ).fetchall()
        # A GLB Alpha can only be submitted when it matches the active theme;
        # the platform otherwise rejects it with PURE_POWER_POOL_THEME after a
        # real POST /submit attempt. Keep the pool to eligible datasets.
        from ..research.themes import active_theme_datasets

        theme_datasets = {
            region: active_theme_datasets(config, region=region, delay=1)
            for region in ("GLB", "ASI")
        }
        filtered = []
        for row in rows:
            item = dict(row)
            region = str(item.get("region") or "").upper()
            dataset = str(item.get("dataset_id") or "")
            if region == "GLB":
                if not theme_datasets["GLB"] or dataset not in theme_datasets["GLB"]:
                    continue
            elif region == "ASI":
                if (
                    theme_datasets["ASI"]
                    and dataset not in theme_datasets["ASI"]
                ):
                    continue
            filtered.append(item)
        rows = filtered
        if int(config.get("submission.max_per_dataset_per_day", 1)) > 0:
            start = quota.cycle_start(config)
            end = quota.next_reset(config)
            today = conn.execute(
                "SELECT (SELECT c.dataset_id FROM expression_candidates c "
                "        WHERE c.alpha_id = a.id LIMIT 1) AS dataset_id "
                "FROM submissions s JOIN alphas a ON a.id = s.alpha_id "
                "WHERE s.status IN ('SUBMITTED','SUBMITTING') "
                "AND s.submitted_at >= ? AND s.submitted_at < ?",
                (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")),
            ).fetchall()
            for row in today:
                dataset = str(row["dataset_id"] or "")
                if dataset:
                    submitted_datasets_today[dataset] = (
                        submitted_datasets_today.get(dataset, 0) + 1
                    )

    if not bool(config.get("submission.family_dedup", True)):
        hold = {
            str(item)
            for item in (config.get("submission.hold_platform_alphas") or [])
        }
        return [
            row_to_dict(row)
            for row in rows
            if str(row["platform_alpha_id"]) not in hold
        ][:limit]

    hold = {
        str(item) for item in (config.get("submission.hold_platform_alphas") or [])
    }
    rows = [row for row in rows if str(row["platform_alpha_id"]) not in hold]
    max_per_dataset = int(config.get("submission.max_per_dataset_per_day", 1))
    dataset_counts = dict(submitted_datasets_today)
    seen_families: set[str] = set()
    seen_expressions: set[str] = set()
    selected: list[dict[str, Any]] = []
    blocked_family = 0
    blocked_dataset = 0
    for row in rows:
        item = row_to_dict(row) or {}
        expression = str(item.get("expression") or "")
        normalized = normalize_expression(expression)
        family = expression_family(expression, operators) if operators else normalized
        if strict_family and family in submitted_families:
            blocked_family += 1
            continue
        if normalized in seen_expressions:
            continue
        if strict_family and family in seen_families:
            continue
        dataset = str(item.get("dataset_id") or "")
        if max_per_dataset > 0 and dataset and dataset_counts.get(dataset, 0) >= max_per_dataset:
            blocked_dataset += 1
            continue
        seen_families.add(family)
        seen_expressions.add(normalized)
        if dataset:
            dataset_counts[dataset] = dataset_counts.get(dataset, 0) + 1
        selected.append(item)
        if len(selected) >= limit:
            break
    if blocked_family or blocked_dataset:
        logger.info(
            "Submission diversity: excluded %s submitted-family and %s same-dataset candidates",
            blocked_family,
            blocked_dataset,
        )
    return selected


def status(config: Config, now: datetime | None = None) -> dict[str, Any]:
    counts = daily_counts(config, now)
    quota_status = quota.status(config, now)
    return {
        "cycle": quota_status,
        "cutoff": quota_status["cutoff_at"],
        "cutoff_reached": quota_status["cutoff_reached"],
        "auto_submit": bool(config.get("submission.auto_submit", True)),
        "daily_min": int(config.get("submission.daily_min", 1)),
        "daily_max": int(config.get("submission.daily_max", 4)),
        "counts": counts,
        "candidates": select_candidates(config, limit=5),
    }
