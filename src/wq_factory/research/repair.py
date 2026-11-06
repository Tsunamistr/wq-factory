"""Near-miss repair: mutate high-quality factors that failed one check."""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..db.candidates import add_candidates
from ..db.connection import connection, row_to_dict
from ..logging import get_logger
from ..platform.settings import merge_settings
from ..utils.json import loads

logger = get_logger("research.repair")

NEUTRALIZATIONS = (
    "SECTOR",
    "INDUSTRY",
    "SUBINDUSTRY",
    "STATISTICAL",
    "CROWDING",
    "SLOW_AND_FAST",
)


def find_near_misses(config: Config, limit: int = 5) -> list[dict[str, Any]]:
    min_sharpe = float(config.get("research.repair_min_sharpe", 1.0))
    min_fitness = float(config.get("research.repair_min_fitness", 0.4))
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.expression, a.settings_json, a.platform_alpha_id,
                   e.sharpe, e.fitness, e.turnover, e.reason
            FROM evaluations e
            JOIN alphas a ON a.id = e.alpha_id
            WHERE e.tier = 'C'
              AND e.sharpe >= ?
              AND e.fitness >= ?
              AND e.id = (
                  SELECT e2.id FROM evaluations e2
                  WHERE e2.alpha_id = a.id ORDER BY e2.rowid DESC LIMIT 1
              )
              AND NOT EXISTS (
                  SELECT 1 FROM expression_candidates c
                  WHERE c.source = 'repair:' || a.id
              )
            ORDER BY e.fitness DESC, e.sharpe DESC
            LIMIT ?
            """,
            (min_sharpe, min_fitness, limit),
        ).fetchall()
    return [row_to_dict(row) for row in rows]


def _mutations(config: Config, alpha: dict[str, Any], max_variants: int = 3) -> list[dict[str, Any]]:
    expression = str(alpha.get("expression") or "")
    reason = str(alpha.get("reason") or "")
    base = merge_settings(config, loads(alpha.get("settings_json"), {}) or {})
    items: list[dict[str, Any]] = []

    def add(expression_value: str, settings: dict[str, Any], note: str) -> None:
        if len(items) >= max_variants:
            return
        items.append(
            {
                "expression": expression_value,
                "settings": settings,
                "hypothesis": f"repair {alpha.get('id')}: {note}; original failure: {reason[:120]}",
            }
        )

    original_neutralization = str(base.get("neutralization") or "")
    for neutralization in NEUTRALIZATIONS:
        if neutralization == original_neutralization:
            continue
        settings = dict(base)
        settings["neutralization"] = neutralization
        add(expression, settings, f"neutralization -> {neutralization}")
        if len(items) >= max_variants:
            break

    if len(items) < max_variants:
        for truncation in (0.01, 0.05):
            if truncation == base.get("truncation"):
                continue
            settings = dict(base)
            settings["truncation"] = truncation
            add(expression, settings, f"truncation -> {truncation}")
            if len(items) >= max_variants:
                break

    if len(items) < max_variants:
        for decay in (0, 6, 12):
            if decay == base.get("decay"):
                continue
            settings = dict(base)
            settings["decay"] = decay
            add(expression, settings, f"decay -> {decay}")
            if len(items) >= max_variants:
                break

    if len(items) < max_variants and any(
        name in reason for name in ("LOW_SUB_UNIVERSE_SHARPE", "CONCENTRATED_WEIGHT")
    ):
        for group in ("sector", "industry"):
            settings = dict(base)
            add(f"group_neutralize({expression}, {group})", settings, f"group_neutralize {group}")
            if len(items) >= max_variants:
                break

    return items


def run_repair(config: Config, limit: int = 5) -> int:
    if not bool(config.get("research.repair_enabled", True)):
        return 0
    near_misses = find_near_misses(config, limit=limit)
    if not near_misses:
        return 0
    max_variants = int(config.get("research.repair_variants_per_alpha", 3))
    added = 0
    for alpha in near_misses:
        items = _mutations(config, alpha, max_variants=max_variants)
        if not items:
            continue
        added += add_candidates(
            config,
            items,
            source=f"repair:{alpha['id']}",
            region=(loads(alpha.get("settings_json"), {}) or {}).get("region"),
            delay=(loads(alpha.get("settings_json"), {}) or {}).get("delay"),
            universe=(loads(alpha.get("settings_json"), {}) or {}).get("universe"),
            priority=20,
        )
        logger.info(
            "Repair %s: %s variants (sharpe=%s fitness=%s)",
            alpha.get("id"),
            len(items),
            alpha.get("sharpe"),
            alpha.get("fitness"),
        )
    return added
