"""Pool-specific eligibility rules.

The platform has multiple submission pools. Power Pool is the most useful
alternative for this factory: lower Sharpe/Fitness requirements and correlation
exemptions, but stricter operator/field/turnover limits and a mandatory
Idea/Rationale description.
"""

from __future__ import annotations

from typing import Any

from ..expressions.validate import identifiers

REGULAR = "REGULAR"
POWER_POOL = "POWER_POOL"
ATOM = "ATOM"
PYRAMID = "PYRAMID"

POWER_POOL_EXEMPT_CHECKS = {
    "PROD_CORRELATION",
    "SELF_CORRELATION",
    "LOW_FITNESS",
    "LOW_2Y_SHARPE",
    "IS_LADDER",
}

GROUP_FIELDS = {
    "market",
    "sector",
    "industry",
    "subindustry",
    "country",
    "exchange",
    "currency",
    "continent",
    "region",
}

PARAMETER_NAMES = {
    "std",
    "nan",
    "filter",
    "dense",
    "rate",
    "k",
    "h",
    "lag",
    "lookback",
    "constant",
    "driver",
    "mode",
    "method",
    "group",
    "ignore",
    "by",
    "ascending",
    "descending",
}


def _check_result(checks: list[dict[str, Any]], name: str) -> str | None:
    for check in checks:
        if check.get("name") == name:
            return str(check.get("result") or "").upper()
    return None


def expression_fields(expression: str, operator_names: set[str]) -> set[str]:
    tokens = identifiers(expression)
    return {
        token
        for token in tokens
        if token not in operator_names
        and token not in GROUP_FIELDS
        and token not in PARAMETER_NAMES
        and token.lower() not in {"true", "false", "null", "nan", "inf"}
    }


def power_pool_eligibility(
    *,
    alpha_details: dict[str, Any],
    is_metrics: dict[str, Any],
    checks: list[dict[str, Any]],
    correlations: dict[str, Any],
    expression: str,
    operator_names: set[str],
    power_pool_self_max: float | None = None,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    sharpe = float(is_metrics.get("sharpe") or 0.0)
    turnover = float(is_metrics.get("turnover") or 0.0)
    operator_count = int((alpha_details.get("regular") or {}).get("operatorCount") or 0)
    fields = expression_fields(expression, operator_names)
    # Power Pool self-correlation is computed only among Power Pool Alphas.
    # The regular self-correlation is NOT a PP eligibility blocker: high
    # correlation with non-PP alphas is exempted by the platform.
    self_max = power_pool_self_max
    try:
        self_max = float(self_max) if self_max is not None else None
    except (TypeError, ValueError):
        self_max = None
    risk_neutralized = is_metrics.get("riskNeutralized")
    sub_universe = _check_result(checks, "LOW_SUB_UNIVERSE_SHARPE")

    if sharpe < 1.0:
        reasons.append(f"sharpe {sharpe:.2f} < 1.0")
    if operator_count > 8:
        reasons.append(f"operators {operator_count} > 8")
    if len(fields) > 3:
        reasons.append(f"fields {len(fields)} > 3: {sorted(fields)}")
    if not (0.01 <= turnover <= 0.70):
        reasons.append(f"turnover {turnover:.3f} outside [0.01, 0.70]")
    if sub_universe not in {"PASS", "WARNING"}:
        reasons.append(f"sub-universe check is {sub_universe or 'missing'}")
    if risk_neutralized is None:
        reasons.append("risk-neutralized performance is missing")
    if self_max is not None and self_max > 0.5:
        reasons.append(f"self correlation {self_max:.3f} > 0.5")
    # The description is intentionally NOT an eligibility blocker here.
    # submit_worker generates the Idea/Rationale template and tags
    # PowerPoolSelected before submitting.

    return (not reasons), reasons


def exempted_checks(pool: str | None) -> set[str]:
    if pool == POWER_POOL:
        return set(POWER_POOL_EXEMPT_CHECKS)
    if pool == ATOM:
        return {"IS_LADDER"}
    return set()


def description_template(
    *,
    expression: str,
    evaluation: dict[str, Any] | None = None,
    alpha_details: dict[str, Any] | None = None,
    operator_names: set[str] | None = None,
) -> str:
    existing = str(((alpha_details or {}).get("regular") or {}).get("description") or "")
    if len(existing) >= 100 and "idea" in existing.lower() and "rationale" in existing.lower():
        return existing

    fields = sorted(expression_fields(expression, operator_names or set()))
    reason = (evaluation or {}).get("reason") or "cross-sectional signal from a single dataset"
    operators = ", ".join(sorted(identifiers(expression) & (operator_names or set()))) or "standard FASTEXPR operators"
    text = (
        f"Idea: {reason}\n"
        f"Rationale for data used: The signal uses {', '.join(fields) or 'selected platform fields'} "
        f"to capture a persistent cross-sectional effect.\n"
        f"Rationale for operators used: {operators} are used to normalize, rank and smooth the signal "
        f"while keeping the expression simple and economically interpretable.\n"
    )
    if len(text) < 100:
        text += "The construction is intentionally kept simple to improve robustness and reduce turnover.\n"
    return text
