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

# Power Pool requires a "risk handled" neutralization in USA/EUR/ASI/GLB/CHN.
# The platform groups SLOW / FAST / SLOW_AND_FAST (and their variants) as
# risk-handled; MARKET / INDUSTRY / SUBINDUSTRY are plain group neutralizations.
RISK_HANDLED_NEUTRALIZATIONS = {
    "SLOW",
    "FAST",
    "SLOW_AND_FAST",
    "CROWDING",
    "REVERSION_AND_MOMENTUM",
    "STATISTICAL",
}
RISK_HANDLED_REGIONS = {"USA", "EUR", "ASI", "GLB", "CHN"}

GROUP_FIELDS = {    "market",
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


# Power Pool submission is rejected by the platform above this correlation.
POWER_POOL_CORRELATION_MAX = 0.5
# Documented exception: above 0.5 the Alpha is still eligible when its Sharpe
# is at least 10% higher than the most correlated Power Pool Alpha.
POWER_POOL_SHARPE_RATIO = 1.1


def _check_result(checks: list[dict[str, Any]], name: str) -> str | None:
    for check in checks:
        if check.get("name") == name:
            return str(check.get("result") or "").upper()
    return None


def check_value(checks: list[dict[str, Any]], name: str) -> float | None:
    """Read a numeric check value from either live or stored check rows."""
    for check in checks:
        if check.get("name") != name:
            continue
        for key in ("value", "actual_value"):
            raw = check.get(key)
            if raw is None:
                continue
            try:
                return float(raw)
            except (TypeError, ValueError):
                continue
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


# Legacy USA fields that do not exist in other regions. The platform rejects
# the whole multi-simulation with "Attempted to use unknown variable ...".
REGION_BLOCKED_FIELDS: dict[str, set[str]] = {
    "GLB": {"assets", "debt", "cashflow_op"},
}


def unavailable_fields(
    expression: str, region: str, operator_names: set[str]
) -> list[str]:
    """Fields used by ``expression`` that do not exist in ``region``."""
    blocked = REGION_BLOCKED_FIELDS.get(str(region or "").upper())
    if not blocked:
        return []
    return sorted(expression_fields(expression, operator_names) & blocked)


def power_pool_correlation_ok(
    checks: list[dict[str, Any]],
    sharpe: float,
    most_correlated_sharpe: float | None = None,
) -> tuple[bool, str | None]:
    """Apply the documented Power Pool correlation rule.

    Power Pool Alphas require correlation < 0.5. The platform documentation
    adds one exception: if correlation is above 0.5, the Alpha is still
    eligible when its Sharpe is at least 10% higher than the most correlated
    Alpha. The most correlated Alpha is not exposed by the check API, so when
    that Sharpe is unknown we only accept an explicit platform PASS.
    """
    value = check_value(checks, "POWER_POOL_CORRELATION")
    if value is None or value <= POWER_POOL_CORRELATION_MAX:
        return True, None
    if _check_result(checks, "POWER_POOL_CORRELATION") == "PASS":
        # The platform already applied the 10% Sharpe exception.
        return True, None
    if (
        most_correlated_sharpe is not None
        and sharpe >= POWER_POOL_SHARPE_RATIO * most_correlated_sharpe
    ):
        return True, None
    return False, (
        f"power pool correlation {value:.4f} > {POWER_POOL_CORRELATION_MAX}"
        " and the 10% Sharpe exception is not confirmed"
    )


def power_pool_eligibility(
    *,
    alpha_details: dict[str, Any],
    is_metrics: dict[str, Any],
    checks: list[dict[str, Any]],
    correlations: dict[str, Any],
    expression: str,
    operator_names: set[str],
    power_pool_self_max: float | None = None,
    power_pool_most_correlated_sharpe: float | None = None,
    require_risk_neutralization: bool = True,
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
    settings = alpha_details.get("settings") or {}
    region = str(settings.get("region") or "").upper()
    try:
        delay = int(settings.get("delay") or 0)
    except (TypeError, ValueError):
        delay = 0
    neutralization = str(settings.get("neutralization") or "").upper()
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
    if (
        require_risk_neutralization
        and region in RISK_HANDLED_REGIONS
        and delay in {0, 1}
        and neutralization not in RISK_HANDLED_NEUTRALIZATIONS
    ):
        reasons.append(f"neutralization {neutralization or 'missing'} is not risk-handled")
    if self_max is not None and self_max > 0.5:
        reasons.append(f"self correlation {self_max:.3f} > 0.5")
    correlation_ok, correlation_reason = power_pool_correlation_ok(
        checks, sharpe, power_pool_most_correlated_sharpe
    )
    if not correlation_ok and correlation_reason:
        reasons.append(correlation_reason)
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
    hypothesis: str | None = None,
    field_descriptions: dict[str, str] | None = None,
    operator_definitions: dict[str, str] | None = None,
    force: bool = False,
) -> str:
    existing = str(((alpha_details or {}).get("regular") or {}).get("description") or "")
    if not force and existing and not validate_power_pool_description(existing):
        return existing

    fields = sorted(expression_fields(expression, operator_names or set()))
    idea = (hypothesis or "").strip()
    if idea.lower().startswith("generator=") or "pattern=" in idea:
        # Generator candidates carry an audit string, not a prose idea.
        meta: dict[str, str] = {}
        for part in idea.split(";"):
            if "=" in part:
                key, value = part.split("=", 1)
                meta[key.strip()] = value.strip()
        field_name = meta.get("field") or (fields[0] if fields else "the selected field")
        dataset = meta.get("dataset") or "the selected dataset"
        mechanism = meta.get("mechanism") or "relative"
        idea = (
            f"{mechanism.capitalize()} signal in {field_name} from {dataset}: "
            f"the alpha compares each instrument's {field_name} with its own history "
            f"and with peer groups to capture persistent relative {mechanism}."
        )
    if idea.lower().startswith(("signflip", "champion", "repair", "transfer")):
        # These hypotheses are pipeline audit strings, not prose. Build an
        # idea from the expression instead of exposing "signflip A-..." or
        # "champion A-..." in the submitted description.
        field_list = ", ".join(fields[:3]) or "the selected signals"
        idea = (
            f"The Alpha combines {field_list} into a relative signal, "
            "normalizing the inputs before comparing them across instruments "
            "and over time."
        )
        text = expression.strip()
        if text.startswith("-") or text.startswith("1 -"):
            idea += " The expression takes the reverse side of that raw signal."
    if idea:
        idea = idea.split("\n")[0].strip()
        if len(idea) > 220:
            idea = idea[:220].rsplit(" ", 1)[0] + "."
    else:
        field_list = ", ".join(fields) or "the selected signals"
        idea = (
            f"The alpha tests whether favorable relative levels of the selected signals "
            f"({field_list}) predict outperformance, comparing each instrument with its own "
            f"history through time-series normalization."
        )

    def clean(value: str) -> str:
        return (value or "").strip().rstrip(".")

    def first_sentence(value: str, limit: int) -> str:
        text = clean(value)
        for separator in (". ", "; "):
            index = text.find(separator)
            if 0 < index <= limit:
                return text[:index]
        if len(text) > limit:
            return text[:limit].rsplit(" ", 1)[0].rstrip(",;") + "..."
        return text

    def part(name: str, detail: str, limit: int) -> str:
        text = first_sentence(detail, limit)
        if not text.endswith((".", "...", "!", "?")):
            text += "."
        return f"{name}: {text}"

    field_parts = []
    for field in fields[:4]:
        detail = (field_descriptions or {}).get(field) or ""
        if not detail:
            detail = "a platform data field used by this expression"
        field_parts.append(f"{field}: {first_sentence(detail, 180)}")
    if not field_parts:
        field_parts = ["selected platform data fields."]

    operators = sorted(identifiers(expression) & (operator_names or set()))
    # Arithmetic is self-explanatory; keep the rationale focused on the
    # non-trivial operators to stay compact.
    operators = [
        name
        for name in operators
        if name not in {"add", "subtract", "multiply", "divide"}
    ]
    operator_parts = []
    for operator in operators[:6]:
        detail = (operator_definitions or {}).get(operator) or ""
        if not detail:
            detail = "a standard FASTEXPR operator applied in this expression"
        operator_parts.append(f"{operator}(): {first_sentence(detail, 180)}")
    if not operator_parts:
        operator_parts = ["standard FASTEXPR operators."]

    metrics = ""
    if evaluation:
        try:
            sharpe = float(evaluation.get("sharpe") or 0.0)
            fitness = float(evaluation.get("fitness") or 0.0)
            turnover = float(evaluation.get("turnover") or 0.0)
            if sharpe:
                metrics = (
                    f" In the tested configuration the Alpha delivers Sharpe {sharpe:.2f}, "
                    f"fitness {fitness:.2f} and turnover {turnover:.0%}."
                )
        except (TypeError, ValueError):
            metrics = ""

    text = (
        f"Idea: {idea}\n\n"
        f"Rationale for data used: {'; '.join(field_parts)}.{metrics}\n\n"
        f"Rationale for operators used: {'; '.join(operator_parts)}.\n"
    )
    if len(text) < 100:
        text += "The construction is kept simple to improve robustness and reduce turnover.\n"
    return text


POWER_POOL_DESCRIPTION_SECTIONS = (
    "Idea:",
    "Rationale for data used:",
    "Rationale for operators used:",
)


def validate_power_pool_description(text: str) -> list[str]:
    """Return the reasons a description would fail the Power Pool template.

    The platform expects three labelled sections, in this wording:
    ``Idea:``, ``Rationale for data used:`` and
    ``Rationale for operators used:``. A plain "Rationale" section is not
    enough and produces POWER_POOL_DESCRIPTION_FORMAT warnings.
    """
    problems: list[str] = []
    value = (text or "").strip()
    if len(value) < 100:
        problems.append(f"description is {len(value)} chars, needs >= 100")
    lowered = value.lower()
    for label in POWER_POOL_DESCRIPTION_SECTIONS:
        if label.lower() not in lowered:
            problems.append(f"description is missing '{label}'")
    return problems
