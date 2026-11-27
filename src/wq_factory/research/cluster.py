"""GLB/D1 Cluster Alpha templates.

A Cluster Alpha is judged on the industry-aggregated book, not on stock
selection. The canonical construction is::

    rank(group_mean(signal, cap, industry))

``group_mean`` aggregates the signal to one value per industry and broadcasts it
to every member; ``rank`` then scores industries against each other market-wide.
Within-industry operators (``group_rank`` / ``group_zscore``) and industry
neutralization destroy exactly the structure the CLUSTER_TEST measures, so they
are deliberately absent here. Settings use MARKET neutralization (see
``research.region_neutralizations`` for GLB).

Templates:
    C1  industry momentum (6/12-month formation)
    C2  equal-weighted industry momentum
    C3  industry-aggregated information (z-scored field)
    C4  industry timing (trend / volatility)
    C5  clusterized existing signal
    C6  rotation x timing
    C7  thin-industry guard
    C8  panic-state gate
"""

from __future__ import annotations

import re
from typing import Any

from ..expressions.arity import validate_arity
from ..expressions.lint import lint_expression
from ..policies.pools import expression_fields
from ..research.history import expression_family

GROUP = "industry"
EXEMPT_OPERATORS = {"ts_backfill", "group_backfill"}


def _count(expression: str, known: set[str]) -> tuple[int, int]:
    calls = [
        name
        for name in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", expression or "")
        if name in known and name not in EXEMPT_OPERATORS
    ]
    return len(calls), len(expression_fields(expression, known))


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


def build_cluster_items(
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
    if str(region or "").upper() != "GLB":
        return []
    ranked = _ranked(fields)
    if not ranked:
        return []
    signal = str(ranked[0].get("id"))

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
                "generator": f"cluster_{template.lower()}",
                "pattern": template,
                "mechanism": mechanism,
                "dataset_id": dataset_id,
                "field_id": signal,
                "family": expression_family(text, known_operators),
                "operators": operators,
                "fields": field_count,
                "score": 0.66,
                "priority": 52,
                "hypothesis": (
                    f"generator=cluster_{template.lower()}; pattern={template}; "
                    f"mechanism={mechanism}; dataset={dataset_id}; signal={signal}; "
                    "industry-aggregated book for the GLB/D1 Cluster theme"
                ),
            }
        )

    # C1: classic 6/12-month industry momentum.
    for window in (126, 252):
        add(
            f"rank(group_mean(ts_delta(close, {window}), cap, {GROUP}))",
            template="C1",
            mechanism=f"industry momentum ({window}d formation)",
            used=["close", "cap"],
        )

    # C2: equal-weight industries so a 200-stock industry cannot dominate.
    add(
        f"group_normalize(rank(group_mean(ts_delta(close, 126), cap, {GROUP})), {GROUP})",
        template="C2",
        mechanism="equal-weighted industry momentum",
        used=["close", "cap"],
    )

    # C3: aggregate an informational field to the industry, then rank industries.
    for window in (252, 126):
        add(
            f"rank(group_mean(ts_zscore({signal}, {window}), cap, {GROUP}))",
            template="C3",
            mechanism=f"industry-aggregated signal ({window}d z-score)",
            used=[signal, "cap"],
        )
    add(
        f"rank(group_mean(ts_mean({signal}, 20), cap, {GROUP}))",
        template="C3",
        mechanism="industry-aggregated smoothed signal",
        used=[signal, "cap"],
    )

    # C4: industry timing on the industry return series.
    add(
        f"rank(ts_mean(group_mean(returns, cap, {GROUP}), 250) / "
        f"ts_std_dev(group_mean(returns, cap, {GROUP}), 60))",
        template="C4",
        mechanism="volatility-adjusted industry trend",
        used=["returns", "cap"],
    )

    # C5: clusterize a simple field signal.
    add(
        f"rank(group_mean({signal}, cap, {GROUP}))",
        template="C5",
        mechanism="clusterized signal level",
        used=[signal, "cap"],
    )

    # C6: rotation x timing: only hold industries whose own trend is positive.
    add(
        f"rank(group_mean(ts_delta(close, 126), cap, {GROUP})) * "
        f"(ts_mean(group_mean(returns, cap, {GROUP}), 20) > 0)",
        template="C6",
        mechanism="industry rotation gated by industry trend",
        used=["close", "returns", "cap"],
    )

    # C7: drop thin industries (a three-stock industry is noise).
    add(
        f"trade_when(group_count(close, {GROUP}) > 5, "
        f"rank(group_mean(ts_delta(close, 126), cap, {GROUP})), -1)",
        template="C7",
        mechanism="industry momentum with thin-industry guard",
        used=["close", "cap"],
    )

    # C8: panic-state gate from the momentum-crash literature.
    add(
        f"trade_when(!(ts_mean(returns, 500) < 0 && "
        f"ts_std_dev(returns, 60) > ts_mean(ts_std_dev(returns, 60), 250)), "
        f"rank(group_mean(ts_delta(close, 126), cap, {GROUP})), -1)",
        template="C8",
        mechanism="industry momentum outside panic states",
        used=["returns", "close", "cap"],
    )

    return items
