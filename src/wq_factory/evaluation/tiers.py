"""Tier A/B/C classification.

Platform checks are the hard floor. Internal quality preferences only decide
whether a passing alpha is Tier A or Tier B.
"""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..platform.checks import hard_failures, pending_checks
from ..policies.pools import POWER_POOL


CORRELATION_NAMES = ("SELF_CORRELATION", "PROD_CORRELATION")


def _correlation_value(correlations: dict[str, Any], kind: str) -> float | None:
    data = correlations.get(kind) or {}
    value = data.get("max")
    if value is None:
        value = data.get("max_value")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def classify(
    config: Config,
    checks: list[dict[str, Any]],
    correlations: dict[str, Any],
    quality_score: float,
    is_metrics: dict[str, Any],
    *,
    exempt_checks: set[str] | None = None,
    pool: str | None = None,
    ignore_pending: set[str] | None = None,
) -> tuple[str, list[str]]:
    """Return (tier, reasons).

    Tier values: A, B, C, PENDING.

    Some checks are only computed by the platform when an Alpha is submitted
    (correlations, data diversity, theme match). Before submission they stay
    PENDING forever, so ``ignore_pending`` lets the caller classify on the
    simulation-time checks it can actually observe. The submission endpoint is
    still the final gate.
    """
    reasons: list[str] = []
    exempt = set(exempt_checks or ())
    ignored = set(ignore_pending or ())

    def is_exempt(check: dict[str, Any]) -> bool:
        name = str(check.get("name"))
        if name in exempt:
            return True
        if pool == POWER_POOL and name == "LOW_SHARPE":
            try:
                return float(check.get("value") or 0.0) >= 1.0
            except (TypeError, ValueError):
                return False
        return False

    failures = [check for check in hard_failures(checks) if not is_exempt(check)]
    if failures:
        names = ", ".join(str(item.get("name")) for item in failures)
        return "C", [f"hard check failure: {names}"]

    threshold = float(config.get("submission.correlation_threshold", 0.7))
    # Power Pool has its own correlation rule (POWER_POOL_CORRELATION plus the
    # 10% Sharpe exception), and the platform exempts regular self/prod
    # correlation for PP submissions. Do not kill a PP candidate on the
    # regular threshold.
    if pool != POWER_POOL:
        for kind, name in (("self", "SELF_CORRELATION"), ("prod", "PROD_CORRELATION")):
            value = _correlation_value(correlations, kind)
            if value is not None and value > threshold:
                return "C", [f"{name} max {value:.4f} > {threshold}"]

    # PENDING correlation checks are resolved by the direct correlation data.
    unresolved: list[str] = []
    for check in pending_checks(checks):
        name = str(check.get("name"))
        if is_exempt(check) or name in ignored:
            continue
        if name in CORRELATION_NAMES:
            kind = "self" if name == "SELF_CORRELATION" else "prod"
            if _correlation_value(correlations, kind) is None:
                unresolved.append(name)
        else:
            unresolved.append(name)
    if unresolved:
        return "PENDING", [f"unresolved checks: {', '.join(unresolved)}"]

    sharpe = float(is_metrics.get("sharpe") or 0.0)
    fitness = float(is_metrics.get("fitness") or 0.0)
    turnover = float(is_metrics.get("turnover") or 0.0)
    min_turnover = float(config.get("quality.tier_a_min_turnover", 0.01))
    max_turnover = float(config.get("quality.tier_a_max_turnover", 0.7))

    tier_a_sharpe = float(config.get("quality.tier_a_sharpe", 1.5))
    tier_a_fitness = float(config.get("quality.tier_a_fitness", 0.7))

    if sharpe >= tier_a_sharpe and fitness >= tier_a_fitness and min_turnover <= turnover <= max_turnover:
        return "A", ["platform checks pass", "internal quality line met"]

    reasons.append("platform checks pass")
    if sharpe < tier_a_sharpe:
        reasons.append(f"sharpe {sharpe:.2f} < {tier_a_sharpe}")
    if fitness < tier_a_fitness:
        reasons.append(f"fitness {fitness:.2f} < {tier_a_fitness}")
    if not (min_turnover <= turnover <= max_turnover):
        reasons.append(f"turnover {turnover:.3f} outside [{min_turnover}, {max_turnover}]")
    return "B", reasons
