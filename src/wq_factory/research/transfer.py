"""USA -> GLB transfer: reuse a validated USA signal in the GLB region.

The forum workshop recommends screening in USA, then transferring a small number
of evidence-supported expressions to GLB with the same structure and comparable
settings, because USA Sharpe is not the same as AMER Sharpe inside GLB. This
module finds strong USA Alphas, verifies that every field still exists in the
GLB scope, and enqueues the identical expression with GLB settings.
"""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..db.candidates import add_candidates
from ..db.connection import connection, row_to_dict
from ..logging import get_logger
from ..policies.pools import expression_fields
from ..research.fields import scan_fields
from ..utils.json import loads

logger = get_logger("research.transfer")


def find_transfer_seeds(config: Config, limit: int = 4) -> list[dict[str, Any]]:
    min_sharpe = float(config.get("research.transfer_min_sharpe", 1.3))
    min_fitness = float(config.get("research.transfer_min_fitness", 0.6))
    max_children = int(config.get("research.transfer_max_children", 2))
    with connection(config) as conn:
        rows = conn.execute(
            """
            WITH latest AS (
                SELECT e.*, ROW_NUMBER() OVER (
                    PARTITION BY e.alpha_id ORDER BY e.created_at DESC, e.id DESC
                ) AS rn
                FROM evaluations e
            )
            SELECT a.id, a.expression, a.settings_json, latest.tier,
                   latest.sharpe, latest.fitness, latest.turnover
            FROM latest
            JOIN alphas a ON a.id = latest.alpha_id
            WHERE latest.rn = 1
              AND latest.tier IN ('A', 'B')
              AND latest.hard_gate = 'PASS'
              AND latest.sharpe >= ?
              AND latest.fitness >= ?
              AND latest.turnover BETWEEN 0.01 AND 0.70
              AND a.status IN ('EVALUATED', 'SIMULATED')
              AND json_extract(a.settings_json, '$.region') = 'USA'
              AND (
                  SELECT COUNT(*) FROM expression_candidates c
                  WHERE c.source = 'transfer:' || a.id
              ) < ?
            ORDER BY latest.sharpe DESC, latest.fitness DESC
            LIMIT ?
            """,
            (min_sharpe, min_fitness, max_children, max(limit * 4, limit)),
        ).fetchall()
    return [row_to_dict(row) for row in rows][:limit]


_FIELD_AVAIL: dict[tuple[str, int, str, str], bool] = {}


def _field_exists(config: Config, field: str) -> bool:
    """Check a single field in the GLB scope (cached)."""
    from ..platform.client import PlatformClient

    key = ("GLB", 1, "TOP3000", field)
    if key in _FIELD_AVAIL:
        return _FIELD_AVAIL[key]
    try:
        payload = PlatformClient.from_config(config).get_datafields(
            region="GLB",
            delay=1,
            universe="TOP3000",
            search=field,
            limit=10,
        )
        exists = any(
            str(item.get("id")) == field for item in payload.get("results") or []
        )
    except Exception:  # noqa: BLE001
        exists = False
    _FIELD_AVAIL[key] = exists
    return exists


def _glb_fields(config: Config, dataset_id: str) -> set[str]:
    fields = scan_fields(
        config,
        dataset_id=dataset_id,
        region="GLB",
        delay=1,
        universe="TOP3000",
        limit=200,
    )
    return {str(field.get("id")) for field in fields if field.get("id")}


def build_transfer_items(
    config: Config,
    seed: dict[str, Any],
    *,
    max_variants: int = 2,
) -> list[dict[str, Any]]:
    expression = str(seed.get("expression") or "").strip()
    if not expression:
        return []
    with connection(config) as conn:
        row = conn.execute(
            "SELECT dataset_id FROM expression_candidates WHERE alpha_id = ? LIMIT 1",
            (seed.get("id"),),
        ).fetchone()
    dataset_id = str((row["dataset_id"] if row else "") or "")
    if not dataset_id:
        return []
    available = _glb_fields(config, dataset_id) if dataset_id else set()
    try:
        from ..platform.client import PlatformClient

        operators = {
            str(item.get("name"))
            for item in PlatformClient.from_config(config).get_operators()
            if item.get("name")
        }
    except Exception:  # noqa: BLE001
        operators = set()
    used = expression_fields(expression, operators)
    if available:
        missing = sorted(field for field in used if field not in available)
    else:
        missing = sorted(field for field in used if not _field_exists(config, field))
    if missing:
        logger.info(
            "Transfer %s skipped: fields missing in GLB %s", seed.get("id"), missing[:4]
        )
        return []

    settings = loads(seed.get("settings_json"), {}) or {}
    target = dict(settings)
    target.update(
        {
            "region": "GLB",
            "delay": 1,
            "universe": "TOP3000",
            "language": "FASTEXPR",
        }
    )
    item = {
        "expression": expression,
        "settings": target,
        "hypothesis": (
            f"transfer {seed.get('id')} from USA to GLB/D1: "
            f"USA Sharpe {seed.get('sharpe')} fitness {seed.get('fitness')}; "
            "same expression, comparable settings"
        ),
    }
    return [item][: max(1, max_variants)]


def run_region_transfer(config: Config, limit: int = 4) -> int:
    if not bool(config.get("research.transfer_enabled", True)):
        return 0
    max_variants = int(config.get("research.transfer_variants", 1))
    added = 0
    for seed in find_transfer_seeds(config, limit=limit):
        items = build_transfer_items(config, seed, max_variants=max_variants)
        if not items:
            continue
        added += add_candidates(
            config,
            items,
            source=f"transfer:{seed['id']}",
            region="GLB",
            delay=1,
            universe="TOP3000",
            priority=int(config.get("research.transfer_priority", 42)),
        )
        logger.info(
            "Transfer %s: %s variants (sharpe=%s)",
            seed.get("id"),
            len(items),
            seed.get("sharpe"),
        )
    return added
