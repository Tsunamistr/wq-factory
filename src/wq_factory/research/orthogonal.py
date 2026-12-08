"""Pool-Orthogonal alpha templates.

The D1 Orthogonal theme qualifies an Alpha through the Pool Orthogonal Sharpe
test, which rewards signal that is *independent* of what is already in the
pool. The most common reason a high-Sharpe Alpha still fails is that it is a
linear restatement of an existing factor::

    rank(signal_a) - rank(signal_b)

Linear rank subtraction is used everywhere, so these structures share a large
amount of factor variance with production Alphas. The fix is a genuine
projection instead of a subtraction::

    group_neutralize(vector_neut(signal_a, signal_b), subindustry)

``vector_neut(a, b)`` returns the component of ``a`` orthogonal to ``b``; the
outer ``group_neutralize`` then strips the remaining sector tilt. This keeps
operator count low (4) while dropping production correlation.

Templates deliberately vary *economic driver* and *holding horizon* rather than
cosmetically swapping operators (ts_rank -> ts_zscore), which only lowers
surface correlation and leaves tail risk identical.

Templates:
    O1  ts_rank orthogonalised against a slow decayed reference
    O2  fast signal orthogonalised against its own slow trend
    O3  two datasets: one orthogonal to the other
    O4  group-neutralised residual of a single field
    O5  horizon split: short momentum vs long reversal residual
    O6  low-turnover structural drift, orthogonalised
"""

from __future__ import annotations

import re
from typing import Any

from ..expressions.arity import validate_arity
from ..expressions.lint import lint_expression
from ..policies.pools import expression_fields
from ..research.history import expression_family

EXEMPT_OPERATORS = {"ts_backfill", "group_backfill"}
GROUP = "subindustry"


def _count(expression: str, known: set[str]) -> tuple[int, int]:
    calls = [
        name
        for name in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", expression or "")
        if name in known and name not in EXEMPT_OPERATORS
    ]
    return len(calls), len(expression_fields(expression, known))


def _ranked(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prefer widely covered, lightly used fields (cheap orthogonal signal)."""

    def score(field: dict[str, Any]) -> float:
        try:
            coverage = float(field.get("coverage") or 0.0)
        except (TypeError, ValueError):
            coverage = 0.0
        try:
            alpha_count = float(field.get("alpha_count") or 0.0)
        except (TypeError, ValueError):
            alpha_count = 0.0
        return coverage - min(alpha_count / 5000.0, 0.3)

    return sorted(
        [field for field in fields if field.get("id")],
        key=score,
        reverse=True,
    )


def build_orthogonal_items(
    *,
    fields: list[dict[str, Any]],
    settings: dict[str, Any],
    dataset_id: str,
    region: str,
    known_operators: set[str],
    operator_specs: dict[str, Any] | None,
    limit: int = 10,
    max_operators: int = 8,
    max_fields: int = 3,
) -> list[dict[str, Any]]:
    """Build vector_neut based candidates for the D1 Orthogonal theme."""
    ranked = _ranked(fields)
    if not ranked:
        return []

    primary = str(ranked[0].get("id"))
    secondary = str(ranked[1].get("id")) if len(ranked) > 1 else primary
    tertiary = str(ranked[2].get("id")) if len(ranked) > 2 else secondary

    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(
        expression: str,
        *,
        template: str,
        mechanism: str,
        used: list[str],
        priority: int = 56,
    ) -> None:
        if len(items) >= max(1, limit):
            return
        text = expression.strip()
        if not text or text in seen:
            return
        if not lint_expression(text).ok:
            return
        operators, field_count = _count(text, known_operators)
        if operators > max_operators or field_count > max_fields:
            return
        if operator_specs and validate_arity(text, operator_specs):
            return
        seen.add(text)
        items.append(
            {
                "expression": text,
                "settings": dict(settings),
                "generator": f"orthogonal_{template.lower()}",
                "pattern": template,
                "mechanism": mechanism,
                "dataset_id": dataset_id,
                "field_id": primary,
                "family": expression_family(text, known_operators),
                "operators": operators,
                "fields": field_count,
                "score": 0.68,
                "priority": priority,
                "hypothesis": (
                    f"generator=orthogonal_{template.lower()}; pattern={template}; "
                    f"mechanism={mechanism}; dataset={dataset_id}; "
                    "vector_neut residual for the D1 Orthogonal theme"
                ),
            }
        )

    # O1: the forum's canonical 4-operator pattern.
    add(
        f"group_neutralize(vector_neut(ts_rank({primary}, 90), "
        f"ts_decay_linear({secondary}, 3)), {GROUP})",
        template="O1",
        mechanism="rank orthogonalised against a slow decayed reference",
        used=[primary, secondary],
    )

    # O2: fast signal stripped of its own slow trend -> pure short-horizon alpha.
    add(
        f"group_neutralize(vector_neut(ts_zscore({primary}, 20), "
        f"ts_mean({primary}, 120)), {GROUP})",
        template="O2",
        mechanism="fast deviation orthogonal to its own slow trend",
        used=[primary],
    )

    # O3: orthogonalise one dataset's signal against a different dataset.
    if secondary != primary:
        add(
            f"group_neutralize(vector_neut(ts_rank({primary}, 60), "
            f"ts_rank({secondary}, 60)), {GROUP})",
            template="O3",
            mechanism="cross-dataset orthogonal residual",
            used=[primary, secondary],
            priority=54,
        )

    # O4: no reference signal; neutralise the field itself at subindustry level.
    add(
        f"group_neutralize(ts_zscore({tertiary}, 60), {GROUP})",
        template="O4",
        mechanism="subindustry-neutral structural drift",
        used=[tertiary],
        priority=50,
    )

    # O5: horizon split -- short momentum vs long reversal residual.
    add(
        f"group_neutralize(vector_neut(ts_delta({primary}, 5), "
        f"ts_delta({primary}, 250)), {GROUP})",
        template="O5",
        mechanism="short momentum orthogonal to long reversal",
        used=[primary],
        priority=54,
    )

    # O6: low-turnover structural drift, useful for a smooth PnL leg.
    add(
        f"group_neutralize(vector_neut(ts_mean({secondary}, 120), "
        f"ts_mean({primary}, 20)), {GROUP})",
        template="O6",
        mechanism="slow structural drift orthogonal to fast signal",
        used=[primary, secondary],
        priority=52,
    )

    return items
