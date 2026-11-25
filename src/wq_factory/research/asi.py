"""Compact ASI/D1 Power Pool templates from the ASI workshop.

The workshop's five structures are deliberately small so they stay inside the
Power Pool limits (<=8 operators including repeats, ts_backfill/group_backfill
exempt; <=3 unique non-exempt fields):

    T1  group_rank(ts_delta(ts_zscore(F / G, 252), 252), country)
    T2  winsorize(group_zscore(ts_rank(group_zscore(ts_backfill(F, 252), country), 20), country), std=4)
    T3  group_rank(ts_rank(ts_delta(F, 20), 120), country)
    T4  reverse(group_zscore(ts_covariance(F, F, 22), exchange))
    T5  group_neutralize(F, densify(group_cartesian_product(industry, country)))

ASI-specific hygiene: ratio templates divide same-currency accounting fields,
the outer group is ``country`` (Japan robustness), VECTOR fields are wrapped in
``vec_avg``, and the default settings are MINVOL1M / SLOW / decay 4 /
truncation 0.08 / max_trade ON.
"""

from __future__ import annotations

import re
from typing import Any

from ..expressions.arity import validate_arity
from ..expressions.lint import lint_expression
from ..policies.pools import expression_fields
from ..research.history import expression_family

GROUP = "country"
WINDOW = 252
REVISION_WINDOW = 120
EXEMPT_OPERATORS = {"ts_backfill", "group_backfill"}


def _count(expression: str, known: set[str]) -> tuple[int, int]:
    calls = [
        name
        for name in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", expression or "")
        if name in known and name not in EXEMPT_OPERATORS
    ]
    fields = expression_fields(expression, known)
    return len(calls), len(fields)


def _is_vector(field: dict[str, Any]) -> bool:
    return str(field.get("type") or "").upper() == "VECTOR"


def _render(field: dict[str, Any]) -> str:
    name = str(field.get("id") or "")
    return f"vec_avg({name})" if _is_vector(field) else name


def _ranked(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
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


def build_asi_items(
    *,
    fields: list[dict[str, Any]],
    settings: dict[str, Any],
    dataset_id: str,
    region: str,
    known_operators: set[str],
    operator_specs: dict[str, Any] | None,
    limit: int = 8,
    max_operators: int = 8,
    max_fields: int = 3,
    min_coverage: float = 0.6,
) -> list[dict[str, Any]]:
    if str(region or "").upper() != "ASI":
        return []
    ranked = [
        field
        for field in _ranked(fields)
        if float(field.get("coverage") or 0.0) >= min_coverage
    ]
    if not ranked:
        ranked = _ranked(fields)
    if not ranked:
        return []

    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(expression: str, *, template: str, mechanism: str, used: list[str]) -> None:
        if len(items) >= max(1, limit):
            return
        text = expression.strip()
        if text in seen:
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
                "generator": f"asi_{template.lower()}",
                "pattern": template,
                "mechanism": mechanism,
                "dataset_id": dataset_id,
                "field_id": used[0] if used else None,
                "family": expression_family(text, known_operators),
                "operators": operators,
                "fields": field_count,
                "score": 0.62,
                "priority": 52,
                "hypothesis": (
                    f"generator=asi_{template.lower()}; pattern={template}; "
                    f"mechanism={mechanism}; dataset={dataset_id}; "
                    f"fields={','.join(used)}"
                ),
            }
        )

    first = ranked[0]
    second = ranked[1] if len(ranked) > 1 else None
    a = _render(first)
    b = _render(second) if second else None

    # T1: same-currency profitability / efficiency ratio over an annual window.
    if b:
        add(
            f"group_rank({a} / {b}, {GROUP})",
            template="T1",
            mechanism="cross-country scale-safe ratio",
            used=[str(first.get("id")), str(second.get("id"))],
        )
        add(
            f"group_rank(ts_zscore({a} / {b}, {WINDOW}), {GROUP})",
            template="T1",
            mechanism="own-history ratio percentile",
            used=[str(first.get("id")), str(second.get("id"))],
        )
        add(
            f"group_rank(ts_delta(ts_zscore({a} / {b}, {WINDOW}), {WINDOW}), {GROUP})",
            template="T1",
            mechanism="year-over-year ratio improvement",
            used=[str(first.get("id")), str(second.get("id"))],
        )

    # T2: double country z-score for the Robust Universe 90% gate.
    add(
        f"winsorize(group_zscore(ts_rank(group_zscore(ts_backfill({a}, {WINDOW}), "
        f"{GROUP}), 20), {GROUP}), std=4)",
        template="T2",
        mechanism="universe-invariant double country normalization",
        used=[str(first.get("id"))],
    )

    # T3: analyst / model revision momentum.
    add(
        f"group_rank(ts_rank(ts_delta({a}, 20), {REVISION_WINDOW}), {GROUP})",
        template="T3",
        mechanism="estimate revision momentum",
        used=[str(first.get("id"))],
    )
    add(
        f"group_rank(ts_rank({a}, {REVISION_WINDOW}), {GROUP})",
        template="T3",
        mechanism="smoothed signal percentile",
        used=[str(first.get("id"))],
    )

    # T4: short-interest variance with convex weight shaping.
    add(
        f"reverse(group_zscore(ts_covariance({a}, {a}, 22), exchange))",
        template="T4",
        mechanism="convex variance shaping by exchange",
        used=[str(first.get("id"))],
    )

    # T5: country x industry neutralization without chained group_neutralize.
    add(
        f"group_neutralize(ts_zscore({a}, {WINDOW}), "
        f"densify(group_cartesian_product(industry, {GROUP})))",
        template="T5",
        mechanism="simultaneous country and industry neutralization",
        used=[str(first.get("id"))],
    )
    add(
        f"group_neutralize(group_rank({a}, {GROUP}), "
        f"densify(group_cartesian_product(industry, {GROUP})))",
        template="T5",
        mechanism="peer-relative country and industry neutralization",
        used=[str(first.get("id"))],
    )

    return items
