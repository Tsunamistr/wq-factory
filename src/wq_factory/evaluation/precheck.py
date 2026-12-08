"""Pre-submit screening from the platform check payload.

The platform only computes SELF/PROD correlation and the other submission-time
checks when an Alpha is submitted, but ``/alphas/{id}/check`` sometimes already
has the numbers. Skipping a submission when a metric clearly fails saves an
attempt; an ``ERROR`` result or a ``FAIL`` without a measured value must NOT
block, because those are platform-side failures, not evidence about the Alpha.
"""

from __future__ import annotations

from typing import Any


def _numeric(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def blocking_checks(
    checks: list[dict[str, Any]] | None,
    *,
    exempt: set[str] | None = None,
    strict_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Checks that clearly fail their metric and should stop a submission.

    Only ``result == FAIL`` with a numeric value counts. ``ERROR`` results and
    failures without a measured value are ignored, as are names in ``exempt``
    (Power Pool tolerates LOW_FITNESS and the regular correlations).
    """
    skip = {str(name).upper() for name in (exempt or ())}
    strict = {str(name).upper() for name in (strict_names or ())}
    blocked: list[dict[str, Any]] = []
    for check in checks or []:
        name = str(check.get("name") or "")
        if name.upper() in skip:
            continue
        if str(check.get("result") or "").upper() != "FAIL":
            continue
        value = _numeric(check.get("value"))
        if value is None:
            # Platform-defined structural checks (e.g. PURE_POWER_POOL_THEME)
            # have no numeric value but are still a hard block.
            if name.upper() in strict:
                blocked.append({"name": name, "value": None, "limit": None})
            continue
        blocked.append(
            {
                "name": name,
                "value": value,
                "limit": _numeric(check.get("limit")),
            }
        )
    return blocked


def blocking_reason(blocked: list[dict[str, Any]]) -> str:
    parts = []
    for item in blocked:
        value = item.get("value")
        limit = item.get("limit")
        if value is None:
            parts.append(str(item["name"]))
        elif limit is None:
            parts.append(f"{item['name']}={value:.4f}")
        else:
            parts.append(f"{item['name']}={value:.4f} (limit {limit:g})")
    return "pre-screen blocked: " + ", ".join(parts)


# Power Pool submissions tolerate LOW_FITNESS and the regular SELF/PROD
# correlation thresholds; POWER_POOL_CORRELATION is still enforced.
# Checks that are purely about theme membership. A FAIL here means the Alpha
# does not qualify for the active campaign, regardless of Sharpe.
THEME_MATCH_CHECKS = {
    "MATCHES_THEMES",
    "MATCHES_THEME",
    "THEME_MATCH",
}

POWER_POOL_EXEMPT_CHECKS = {
    "LOW_FITNESS",
    "LOW_SHARPE",
    "SELF_CORRELATION",
    "PROD_CORRELATION",
}
