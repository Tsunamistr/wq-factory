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
        "ts_zscore(operating_income / assets, {window})",
        "ts_zscore(revenue / assets, {window})",
        "ts_zscore((assets - liabilities) / assets, {window})",
        "group_rank(ts_zscore(cashflow_op / assets, {window}), sector)",
    ],
    "quality": [
        "ts_zscore(cashflow_op / assets, {window})",
        "ts_zscore((assets - debt_lt) / assets, {window})",
        "ts_zscore(operating_income / assets, {window})",
        "ts_zscore(revenue / assets, {window})",
        "group_rank(ts_zscore(operating_income / assets, {window}), sector)",
    ],
    "value": [
        "ts_zscore(assets / debt, {window})",
        "ts_zscore((assets - debt) / assets, {window})",
        "ts_zscore(cashflow_op / assets, {window})",
        "ts_zscore(revenue / assets, {window})",
    ],
    # Analyst fields below are taken from the USA/TOP3000 catalog: revision
    # breadth (analyst_revision_horizons), estimate momentum and dispersion
    # (analyst15) and consensus EPS (analyst69).
    "analyst": [
        "ts_zscore(analyst_count_increasing_next_quarter_revenue_30d_long - analyst_count_decreasing_next_quarter_revenue_30d_long, {window})",
        "rank(analyst_count_increasing_next_quarter_revenue_30d_long - analyst_count_decreasing_next_quarter_revenue_30d_long)",
        "ts_zscore(anl15_bps_gr_cal_fy2_1m_chg, {window})",
        "ts_zscore(anl15_bps_gr_cal_fy2_3m_chg, {window})",
        "group_rank(ts_zscore(anl15_bps_gr_cal_fy2_1m_chg, {window}), sector)",
        "ts_zscore(anl15_bps_gr_cal_fy2_st_dev / anl15_bps_gr_cal_fy2_pe, {window})",
        "ts_zscore(anl69_aeps_best_eeps_nxt_yr / anl69_aeps_best_eeps_cur_yr, {window})",
        "rank(anl69_aeps_best_eeps_nxt_yr / anl69_aeps_best_eeps_cur_yr)",
        "ts_zscore(anl15_bps_gr_cal_fy2_ests, {window})",
    ],
    "pv": [
        "ts_zscore(close / ts_delay(close, 22) - 1, {window})",
        "ts_rank(close / ts_delay(close, 60) - 1, {window})",
        "ts_zscore(ts_mean(volume, 5) / ts_mean(volume, 60), {window})",
        "ts_zscore(close / ts_mean(close, 20), {window})",
        "ts_zscore((high - low) / close, {window})",
    ],
    "momentum": [
        "ts_zscore(close / ts_delay(close, 22) - 1, {window})",
        "ts_rank(close / ts_delay(close, 60) - 1, {window})",
        "group_rank(ts_zscore(close / ts_delay(close, 120) - 1, {window}), sector)",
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
    "analyst": [
        "ts_zscore(analyst_count_increasing_next_quarter_revenue_30d_long - analyst_count_decreasing_next_quarter_revenue_30d_long, {window})",
        "ts_zscore(anl15_bps_gr_cal_fy2_1m_chg, {window})",
        "ts_zscore(anl69_aeps_best_eeps_nxt_yr / anl69_aeps_best_eeps_cur_yr, {window})",
    ],
    "pv": [
        "ts_zscore(close / ts_delay(close, 22) - 1, {window})",
        "ts_zscore(ts_mean(volume, 5) / ts_mean(volume, 60), {window})",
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
