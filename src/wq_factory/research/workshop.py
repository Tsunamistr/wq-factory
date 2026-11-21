"""Workshop template bank for GLB/D1 Power Pool research.

The forum workshop "Getting Started with GLB/D1 Power Pool" lists seven small,
interpretable structures. They are deliberately simple (one to three fields,
one to eight operators) so they stay inside the Power Pool structural limits:

    T1  F / G                       ratio
    T2  B - S                       benchmark gap
    T3  (F - G) / H                 scaled difference
    T4  ts_delta(F, k)              recent improvement
    T5  -ts_corr(F, G, k)           dynamic relationship
    T6  -ts_std_dev(F, k)           stability
    T7  ts_regression(F, ts_step(1), k, rettype=2)   trend slope

Each template is paired with group_rank(..., industry), ts_rank(..., d) or the
combination, and validated against the platform operator specs.
"""

from __future__ import annotations

from typing import Any

from ..expressions.arity import validate_arity
from ..expressions.lint import lint_expression
from ..expressions.validate import identifiers
from ..policies.pools import expression_fields
from ..research.history import expression_family

GROUP = "industry"
WINDOWS = (5, 22, 66)


def _count(expression: str, known: set[str]) -> tuple[int, int]:
    calls = [
        name
        for name in __import__("re").findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", expression)
        if name in known and name not in {"ts_backfill", "group_backfill"}
    ]
    fields = expression_fields(expression, known)
    return len(calls), len(fields)


def build_workshop_items(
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
) -> list[dict[str, Any]]:
    names = [str(field.get("id")) for field in fields if field.get("id")]
    if not names:
        return []

    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(
        expression: str,
        *,
        template: str,
        mechanism: str,
        used: list[str],
    ) -> None:
        if len(items) >= max(1, limit):
            return
        text = expression.strip()
        if text in seen:
            return
        lint = lint_expression(text)
        if not lint.ok:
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
                "generator": f"workshop_{template.lower()}",
                "pattern": template,
                "mechanism": mechanism,
                "dataset_id": dataset_id,
                "field_id": used[0] if used else None,
                "family": expression_family(text, known_operators),
                "operators": operators,
                "fields": field_count,
                "score": 0.60,
                "priority": 54,
                "hypothesis": (
                    f"generator=workshop_{template.lower()}; pattern={template}; "
                    f"mechanism={mechanism}; dataset={dataset_id}; "
                    f"fields={','.join(used)}"
                ),
            }
        )

    f = names[0]
    g = names[1] if len(names) > 1 else None
    h = names[2] if len(names) > 2 else None

    # T1: valuation / efficiency ratio.
    if g:
        for expr, mech in (
            (f"{f} / {g}", "ratio: higher is better"),
            (f"group_rank({f} / {g}, {GROUP})", "peer-relative ratio"),
            (f"ts_rank({f} / {g}, 22)", "own-history ratio percentile"),
            (f"group_rank(ts_rank({f} / {g}, 22), {GROUP})", "peer and history ratio"),
        ):
            add(expr, template="T1", mechanism=mech, used=[f, g])

    # T2: benchmark gap.
    if g:
        add(f"{g} - {f}", template="T2", mechanism="benchmark gap", used=[g, f])
        add(
            f"group_rank({g} - {f}, {GROUP})",
            template="T2",
            mechanism="peer-relative benchmark gap",
            used=[g, f],
        )

    # T3: scaled difference.
    if g and h:
        add(
            f"group_rank(({f} - {g}) / {h}, {GROUP})",
            template="T3",
            mechanism="scaled difference",
            used=[f, g, h],
        )

    # T4: recent improvement.
    for window in (5, 22):
        add(
            f"group_rank(ts_delta({f}, {window}), {GROUP})",
            template="T4",
            mechanism=f"recent change over {window} days",
            used=[f],
        )

    # T5: dynamic relationship.
    if g:
        add(
            f"group_rank(-ts_corr({f}, {g}, 22), {GROUP})",
            template="T5",
            mechanism="low co-movement with the paired signal",
            used=[f, g],
        )

    # T6: stability.
    add(
        f"group_rank(-ts_std_dev({f}, 22), {GROUP})",
        template="T6",
        mechanism="stability of the signal",
        used=[f],
    )

    # T7: trend slope.
    add(
        f"group_rank(ts_regression({f}, ts_step(1), 22, rettype=2), {GROUP})",
        template="T7",
        mechanism="trend slope of the signal",
        used=[f],
    )

    return items
