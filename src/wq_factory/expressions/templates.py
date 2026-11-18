"""Small template library for the first autonomous loop.

The LLM research agents will replace/extend this in M5. M3 needs a
deterministic, conservative source of expressions so the scheduler can run.
"""

from __future__ import annotations

from typing import Any

from .lint import ensure_valid

_WINDOWS = (10, 20, 30, 60, 120)

_TEMPLATES = {
    "fundamental": [
        "ts_zscore((assets - debt_lt) / assets, {window})",
        "ts_zscore(assets / debt, {window})",
        "ts_zscore((assets - debt) / assets, {window}) + 0.3 * ts_zscore(cashflow_op / assets, {window})",
        "ts_zscore(cashflow_op / assets, {window})",
        "ts_rank((assets - debt_lt) / assets, {window})",
    ],
    "quality": [
        "ts_zscore(cashflow_op / assets, {window})",
        "ts_zscore((assets - debt_lt) / assets, {window})",
        "ts_zscore(operating_income / assets, {window})",
    ],
    "value": [
        "ts_zscore(assets / debt, {window})",
        "ts_zscore((assets - debt) / assets, {window})",
        "ts_zscore(cashflow_op / assets, {window})",
    ],
}

_EXPLORATION_TEMPLATES = {
    "fundamental": [
        "ts_zscore(cashflow_op / assets, {window})",
        "ts_zscore(operating_income / assets, {window})",
        "ts_zscore((assets - debt_lt) / assets, {window})",
    ],
    "quality": [
        "ts_zscore(operating_income / assets, {window})",
        "ts_zscore(cashflow_op / assets, {window})",
    ],
}


def _render(templates: list[str], limit: int) -> list[str]:
    expressions: list[str] = []
    seen: set[str] = set()
    for template in templates:
        for window in _WINDOWS:
            expression = template.format(window=window)
            ensure_valid(expression)
            if expression not in seen:
                seen.add(expression)
                expressions.append(expression)
            if len(expressions) >= limit:
                return expressions
    return expressions


def generate_expressions(direction: dict[str, Any] | None, limit: int = 8) -> list[str]:
    family = str((direction or {}).get("dataset_family") or "fundamental").lower()
    templates = _TEMPLATES.get(family)
    if not templates:
        # Unknown families are field-driven; do not fall back to fundamental
        # templates or a switch would silently keep the old family.
        return []
    return _render(templates, limit)


def generate_exploration_expressions(direction: dict[str, Any] | None, limit: int = 8) -> list[str]:
    family = str((direction or {}).get("dataset_family") or "fundamental").lower()
    templates = _EXPLORATION_TEMPLATES.get(family)
    if not templates:
        return []
    return _render(templates, limit)
