"""Simple yield feedback for generated candidates and templates.

The generator/idea pipeline records ``source`` and ``pattern=...`` in every
candidate row.  This module turns the recent candidate -> alpha -> evaluation
chain into per-source, per-pattern and per-dataset yield metrics.  The idea
service uses it to slightly prefer templates that historically produced
evaluated/usable alphas and to down-weight templates with poor outcomes.

It is intentionally a light SQL read, not a full attribution system.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import timedelta
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict
from ..utils.time import utc_now

_PATTERN = re.compile(r"pattern=([^;]+)")
_CACHE: dict[tuple[str, int, int], tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 60.0


def _pattern(hypothesis: str | None) -> str:
    match = _PATTERN.search(str(hypothesis or ""))
    return match.group(1).strip() if match else ""


def _empty_bucket() -> dict[str, Any]:
    return {
        "generated": 0,
        "linked": 0,
        "evaluated": 0,
        "tier_ab": 0,
        "submittable": 0,
        "avg_sharpe": 0.0,
        "avg_fitness": 0.0,
        "best_sharpe": None,
    }


def _add(bucket: dict[str, Any], row: dict[str, Any]) -> None:
    bucket["generated"] += 1
    if row.get("alpha_id"):
        bucket["linked"] += 1
    sharpe = row.get("sharpe")
    fitness = row.get("fitness")
    if sharpe is not None or fitness is not None:
        bucket["evaluated"] += 1
        bucket["_sharpe_sum"] = bucket.get("_sharpe_sum", 0.0) + float(sharpe or 0)
        bucket["_fitness_sum"] = bucket.get("_fitness_sum", 0.0) + float(fitness or 0)
        bucket["best_sharpe"] = max(
            float(bucket["best_sharpe"]) if bucket.get("best_sharpe") is not None else float("-inf"),
            float(sharpe or 0),
        )
    tier = str(row.get("tier") or "").upper()
    if tier in {"A", "B"}:
        bucket["tier_ab"] += 1
        if (
            str(row.get("hard_gate") or "").upper() == "PASS"
            and str(row.get("alpha_status") or "").upper() == "EVALUATED"
        ):
            bucket["submittable"] += 1


def _finalise(bucket: dict[str, Any]) -> dict[str, Any]:
    evaluated = int(bucket.get("evaluated") or 0)
    if evaluated:
        bucket["avg_sharpe"] = round(float(bucket.get("_sharpe_sum", 0.0)) / evaluated, 3)
        bucket["avg_fitness"] = round(float(bucket.get("_fitness_sum", 0.0)) / evaluated, 3)
    if bucket.get("best_sharpe") is None:
        bucket["best_sharpe"] = None
    else:
        bucket["best_sharpe"] = round(float(bucket["best_sharpe"]), 3)
    bucket.pop("_sharpe_sum", None)
    bucket.pop("_fitness_sum", None)
    return bucket


def summary(config: Config, *, days: int = 30, limit: int = 5000) -> dict[str, Any]:
    """Return recent candidate yield grouped by source, pattern and dataset."""
    days = max(1, int(days))
    limit = max(1, int(limit))
    key = (str(config.root), days, limit)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached and now - cached[0] < _CACHE_TTL:
            return cached[1]
    since = (utc_now() - timedelta(days=days)).isoformat(timespec="seconds")
    rows = []
    with connection(config) as conn:
        result = conn.execute(
            """
            SELECT c.source, c.dataset_id, c.hypothesis, c.status AS candidate_status,
                   a.id AS alpha_id, a.tier, a.status AS alpha_status,
                   e.sharpe, e.fitness, e.turnover, e.hard_gate
            FROM expression_candidates c
            LEFT JOIN alphas a ON a.id = c.alpha_id
            LEFT JOIN evaluations e ON e.id = (
                SELECT MAX(e2.id) FROM evaluations e2 WHERE e2.alpha_id = a.id
            )
            WHERE c.created_at >= ?
            ORDER BY c.created_at DESC
            LIMIT ?
            """,
            (since, limit),
        ).fetchall()
        rows = [dict(row_to_dict(row) or {}) for row in result]
    totals = _empty_bucket()
    by_source: dict[str, dict[str, Any]] = {}
    by_pattern: dict[str, dict[str, Any]] = {}
    by_dataset: dict[str, dict[str, Any]] = {}
    for row in rows:
        _add(totals, row)
        source = str(row.get("source") or "unknown")
        if source.startswith("repair:"):
            source = "repair"
        dataset = str(row.get("dataset_id") or "unknown")
        pattern = _pattern(row.get("hypothesis"))
        _add(by_source.setdefault(source, _empty_bucket()), row)
        _add(by_dataset.setdefault(dataset, _empty_bucket()), row)
        if pattern:
            _add(by_pattern.setdefault(pattern, _empty_bucket()), row)
    payload = {
        "days": days,
        "window_candidates": len(rows),
        "totals": _finalise(totals),
        "by_source": {name: _finalise(bucket) for name, bucket in by_source.items()},
        "by_pattern": {name: _finalise(bucket) for name, bucket in by_pattern.items()},
        "by_dataset": {name: _finalise(bucket) for name, bucket in by_dataset.items()},
    }
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), payload)
    return payload


def pattern_bonus(
    pattern_stats: dict[str, dict[str, Any]] | None,
    pattern: str,
    *,
    min_evaluated: int = 10,
) -> float:
    """Small score adjustment based on a template's realised yield."""
    stats = (pattern_stats or {}).get(str(pattern or ""))
    if not stats:
        return 0.0
    evaluated = int(stats.get("evaluated") or 0)
    if evaluated < min_evaluated:
        return 0.0
    avg_sharpe = float(stats.get("avg_sharpe") or 0.0)
    tier_ab = int(stats.get("tier_ab") or 0)
    submittable = int(stats.get("submittable") or 0)
    if submittable > 0 or tier_ab / max(1, evaluated) >= 0.05 or avg_sharpe >= 1.0:
        return 0.15
    if avg_sharpe < 0.5:
        return -0.2
    return 0.0
