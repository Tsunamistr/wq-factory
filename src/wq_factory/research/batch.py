"""Deterministic batch generation and pruning for research candidates.

The LLM agents are good at proposing a handful of mechanisms, but generating
every expression one by one is slow. This module expands a small set of fields
and construction patterns into a larger pool, then prunes it by structural
family, field, Power Pool limits and novelty before anything reaches the
simulation queue.
"""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..expressions.hash import normalize_expression
from ..expressions.lint import ensure_valid, lint_expression
from ..expressions.validate import identifiers
from ..policies.pools import expression_fields
from ..research.history import expression_family
from ..utils.json import dumps

WINDOWS = (5, 10, 20, 60)
GROUPS = ("sector", "industry", "subindustry")

# (name, template, score bonus, mechanism)
PATTERNS = (
    ("zscore_group", "group_rank(ts_zscore(ts_backfill({f}, 60), {w}), {g})", 1.0, "level"),
    ("rank_group", "group_zscore(ts_rank(ts_backfill({f}, 60), {w}), {g})", 1.0, "level"),
    ("delta_group", "group_rank(ts_delta(ts_backfill({f}, 60), {w}), {g})", 1.25, "revision"),
    ("avdiff_group", "group_rank(ts_av_diff(ts_backfill({f}, 60), {w}), {g})", 1.25, "revision"),
    ("std_group", "group_rank(ts_std_dev(ts_backfill({f}, 60), {w}), {g})", 0.95, "dispersion"),
    (
        "ratio_mean",
        "group_rank(divide(ts_backfill({f}, 60), ts_mean(ts_backfill({f}, 60), {w})), {g})",
        1.15,
        "revision",
    ),
    ("zscore_delta", "ts_zscore(ts_delta(ts_backfill({f}, 60), {w}), 60)", 1.25, "revision"),
    ("winsor_rank", "rank(winsorize(ts_backfill({f}, 60), std=4))", 0.8, "level"),
)

PAIR_PATTERNS = (
    ("pair_spread", "group_rank(subtract(rank({f1}), rank({f2})), {g})", 1.15),
    ("pair_neut", "group_neutralize(subtract(rank({f1}), rank({f2})), {g})", 1.1),
    (
        "pair_scaled",
        "divide(subtract({f1}, {f2}), add(abs({f1}), abs({f2})))",
        1.0,
    ),
)


def _settings_key(settings: dict[str, Any]) -> str:
    return dumps(settings)


def _operator_count(expression: str, operators: set[str]) -> int:
    return len(identifiers(expression) & operators)


def _field_count(expression: str, operators: set[str]) -> int:
    return len(expression_fields(expression, operators))


def generate_batch(
    config: Config,
    *,
    fields: list[dict[str, Any]],
    settings: dict[str, Any],
    known_operators: set[str],
    history: list[dict[str, Any]] | None = None,
    limit: int = 10,
    pool_size: int = 240,
    per_field: int = 5,
    per_family: int = 3,
    per_pattern: int = 2,
) -> list[dict[str, Any]]:
    """Expand and prune a deterministic candidate pool."""
    if not fields or limit <= 0:
        return []
    max_operators = int(config.get("research.batch_max_operators", 8))
    max_fields = int(config.get("research.batch_max_fields", 3))
    history_families = {
        expression_family(str(item.get("expression") or ""), known_operators)
        for item in (history or [])
        if item.get("expression")
    }
    ranked_fields = sorted(
        fields,
        key=lambda item: float(item.get("score") or 0),
        reverse=True,
    )[:8]
    pool: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(
        expression: str,
        note: str,
        score: float,
        field_id: str | None = None,
        pattern: str = "",
    ) -> None:
        if len(pool) >= pool_size:
            return
        lint = lint_expression(expression)
        if not lint.ok:
            return
        operators = _operator_count(expression, known_operators)
        field_count = _field_count(expression, known_operators)
        if operators > max_operators or field_count > max_fields:
            return
        try:
            ensure_valid(expression)
        except ValueError:
            return
        normalized = normalize_expression(expression)
        key = (normalized, _settings_key(settings))
        if key in seen:
            return
        seen.add(key)
        family = expression_family(expression, known_operators)
        novelty_penalty = 0.35 if family in history_families else 0.0
        pool.append(
            {
                "expression": expression,
                "settings": dict(settings),
                "field_id": field_id,
                "pattern": pattern,
                "family": family,
                "operators": operators,
                "fields": field_count,
                "score": round(score - 0.03 * operators - novelty_penalty, 4),
                "hypothesis": note,
                "priority": 55,
            }
        )

    for field in ranked_fields:
        field_id = str(field.get("id") or "")
        if not field_id:
            continue
        base = float(field.get("score") or 0)
        for name, template, bonus, mechanism in PATTERNS:
            for window in WINDOWS:
                for group in GROUPS:
                    expression = template.format(f=field_id, w=window, g=group)
                    add(
                        expression,
                        f"batch {name} on {field_id} window={window} group={group}",
                        base + bonus,
                        field_id,
                        name,
                    )
                    if len(pool) >= pool_size:
                        break
                if len(pool) >= pool_size:
                    break
            if len(pool) >= pool_size:
                break

    # Cross-field pairs catch dispersion/agreement mechanisms.
    top_fields = [str(item.get("id")) for item in ranked_fields[:4] if item.get("id")]
    for index, first in enumerate(top_fields):
        for second in top_fields[index + 1 :]:
            for name, template, bonus in PAIR_PATTERNS:
                for group in GROUPS:
                    expression = template.format(f1=first, f2=second, g=group)
                    add(
                        expression,
                        f"batch {name} on {first} vs {second} group={group}",
                        bonus,
                        first,
                        name,
                    )

    # Prune in tiers so the batch is genuinely diverse rather than three
    # group variants of the same field and pattern.
    #
    # Tier 1: one expression per (field, pattern) and per family.
    # Tier 2: allow a second window/group for the same (field, pattern).
    # Tier 3: relax the family cap but keep the per-field cap.
    # Tier 4: fill whatever is left.
    pool.sort(key=lambda item: item["score"], reverse=True)
    field_counts: dict[str, int] = {}
    family_counts: dict[str, int] = {}
    pattern_counts: dict[str, int] = {}
    combo_counts: dict[tuple[str, str], int] = {}
    selected: list[dict[str, Any]] = []

    def try_add(
        item: dict[str, Any],
        *,
        combo_cap: int,
        family_cap: int | None,
        pattern_cap: int | None,
    ) -> bool:
        field_id = str(item.get("field_id") or "")
        family = str(item.get("family") or "")
        pattern = str(item.get("pattern") or "")
        combo = (field_id, pattern)
        if field_id and field_counts.get(field_id, 0) >= per_field:
            return False
        if combo_counts.get(combo, 0) >= combo_cap:
            return False
        if pattern_cap is not None and pattern and pattern_counts.get(pattern, 0) >= pattern_cap:
            return False
        if family_cap is not None and family and family_counts.get(family, 0) >= family_cap:
            return False
        if field_id:
            field_counts[field_id] = field_counts.get(field_id, 0) + 1
        if family:
            family_counts[family] = family_counts.get(family, 0) + 1
        if pattern:
            pattern_counts[pattern] = pattern_counts.get(pattern, 0) + 1
        combo_counts[combo] = combo_counts.get(combo, 0) + 1
        selected.append(item)
        return True

    for item in pool:
        if try_add(
            item, combo_cap=1, family_cap=per_family, pattern_cap=per_pattern
        ) and len(selected) >= limit:
            return selected
    for item in pool:
        if item in selected:
            continue
        if try_add(
            item, combo_cap=2, family_cap=per_family, pattern_cap=per_pattern
        ) and len(selected) >= limit:
            return selected
    for item in pool:
        if item in selected:
            continue
        if try_add(
            item, combo_cap=2, family_cap=None, pattern_cap=per_pattern + 1
        ) and len(selected) >= limit:
            return selected
    for item in pool:
        if item in selected:
            continue
        if try_add(item, combo_cap=3, family_cap=None, pattern_cap=None) and len(
            selected
        ) >= limit:
            return selected
    # Returning fewer diverse expressions is better than filling the batch
    # with near-duplicates of one field.
    return selected
