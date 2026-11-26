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

# Verified ASI field mappings from the workshop. Exact IDs win; otherwise the
# first scanned field whose ID contains the token is used. Datasets without an
# entry fall back to the coverage-ranked fields.
PREFERRED_FIELDS: dict[str, dict[str, Any]] = {
    "fundamental23": {
        "ratio": [("ebit", "assets"), ("ebit", "sales"), ("cashflow_op", "assets")],
        "single": ["return_equity", "cashflow_op", "ebit"],
    },
    "fundamental17": {
        "ratio": [
            ("fnd17_qebit", "fnd17_qatq"),
            ("fnd17_ebit", "fnd17_assets"),
        ],
        "single": ["fnd17_qebit", "fnd17_fcfq", "fnd17_qroepct"],
    },
    "analyst69": {
        "single": [
            "anl69_epsl_best_eeps_cur_yr",
            "anl69_epsl_best_eeps_nxt_yr",
            "anl69_best_ebit_4wk_dn",
        ],
    },
    "model26": {
        "single": [
            "analyst_revision_primary_earnings_score",
            "analyst_revision_revenue_score",
            "global_percentile_score",
        ],
    },
    "model138": {
        "single": ["mdl138_vd_3idp", "mdl138_vd_4idp", "mdl138_qpdi5_sale_empl"],
    },
    "shortinterest3": {
        "single": [
            "min_loan_rate_p5_twn",
            "average_loan_duration_days_p5_twn",
            "max_loan_rate_p5_twn",
        ],
    },
    "imbalance5": {"single": ["imb5_score"]},
    "model38": {"single": ["backfill_projected_earnings_fy11"]},
    "model77": {"single": []},
}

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

    by_id = {str(field.get("id")): field for field in ranked}

    def resolve(name: str) -> dict[str, Any] | None:
        if name in by_id:
            return by_id[name]
        for field_id, field in by_id.items():
            if name.lower() in field_id.lower():
                return field
        return None

    preferred = PREFERRED_FIELDS.get(str(dataset_id), {})
    ratio_pair: tuple[dict[str, Any], dict[str, Any]] | None = None
    for first_name, second_name in preferred.get("ratio", []):
        first_field = resolve(str(first_name))
        second_field = resolve(str(second_name))
        if first_field is not None and second_field is not None:
            ratio_pair = (first_field, second_field)
            break
    single: dict[str, Any] | None = None
    for name in preferred.get("single", []):
        single = resolve(str(name))
        if single is not None:
            break
    if single is None:
        single = ranked[0]

    # Build several variants per dataset so repeated fills keep producing new
    # expressions instead of re-emitting the same eight and adding nothing.
    ratios: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for first_name, second_name in preferred.get("ratio", []):
        first_field = resolve(str(first_name))
        second_field = resolve(str(second_name))
        if first_field is not None and second_field is not None:
            ratios.append((first_field, second_field))

    singles: list[dict[str, Any]] = []
    for name in preferred.get("single", []):
        field = resolve(str(name))
        if field is not None and field not in singles:
            singles.append(field)
    for pair in ratios:
        for field in pair:
            if field not in singles:
                singles.append(field)
    if not singles:
        singles = ranked[:1]

    # T1: same-currency profitability / efficiency ratio, annual and half-year
    # windows plus a year-over-year improvement variant.
    for first_field, second_field in ratios[:2]:
        a = _render(first_field)
        b = _render(second_field)
        used = [str(first_field.get("id")), str(second_field.get("id"))]
        for window in (WINDOW, WINDOW // 2):
            add(
                f"group_rank(ts_zscore({a} / {b}, {window}), {GROUP})",
                template="T1",
                mechanism=f"own-history ratio percentile ({window}d)",
                used=used,
            )
        add(
            f"group_rank(ts_delta(ts_zscore({a} / {b}, {WINDOW}), {WINDOW}), {GROUP})",
            template="T1",
            mechanism="year-over-year ratio improvement",
            used=used,
        )

    # T2 / T3 / T5 for up to three preferred single fields.
    for field in singles[:3]:
        a = _render(field)
        used = [str(field.get("id"))]
        for window in (WINDOW, WINDOW // 2):
            add(
                f"winsorize(group_zscore(ts_rank(group_zscore(ts_backfill({a}, "
                f"{window}), {GROUP}), 20), {GROUP}), std=4)",
                template="T2",
                mechanism=f"universe-invariant double country normalization ({window}d)",
                used=used,
            )
        add(
            f"group_rank(ts_rank(ts_delta({a}, 20), {REVISION_WINDOW}), {GROUP})",
            template="T3",
            mechanism="estimate revision momentum",
            used=used,
        )
        add(
            f"group_rank(ts_rank(ts_delta({a}, 60), {REVISION_WINDOW}), {GROUP})",
            template="T3",
            mechanism="quarterly revision momentum",
            used=used,
        )
        add(
            f"group_neutralize(ts_zscore({a}, {WINDOW}), "
            f"densify(group_cartesian_product(industry, {GROUP})))",
            template="T5",
            mechanism="simultaneous country and industry neutralization",
            used=used,
        )
        add(
            f"group_neutralize(group_rank({a}, {GROUP}), "
            f"densify(group_cartesian_product(industry, {GROUP})))",
            template="T5",
            mechanism="peer-relative country and industry neutralization",
            used=used,
        )
        # T4 only for loan/short-interest fields.
        if str(dataset_id) == "shortinterest3" or any(
            token in str(field.get("id") or "").lower()
            for token in ("loan", "short", "borrow")
        ):
            add(
                f"reverse(group_zscore(ts_covariance({a}, {a}, 22), exchange))",
                template="T4",
                mechanism="convex variance shaping by exchange",
                used=used,
            )

    return items
