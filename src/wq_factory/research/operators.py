"""Compact operator reference for the Engineer agent.

The platform returns full definitions for every operator. Sending all of them
to the LLM is wasteful, but sending only names leads to arity mistakes such as
``hump(x, 0.02)`` or ``bucket(rank(x))``. This module keeps the signatures of
the operators that appear in almost every alpha.
"""

from __future__ import annotations

from typing import Any

COMMON_OPERATORS: tuple[str, ...] = (
    "rank",
    "zscore",
    "scale",
    "normalize",
    "winsorize",
    "hump",
    "bucket",
    "trade_when",
    "if_else",
    "add",
    "subtract",
    "multiply",
    "divide",
    "log",
    "sqrt",
    "abs",
    "sign",
    "power",
    "reverse",
    "ts_mean",
    "ts_sum",
    "ts_std_dev",
    "ts_zscore",
    "ts_rank",
    "ts_delta",
    "ts_delay",
    "ts_decay_linear",
    "ts_backfill",
    "ts_regression",
    "ts_corr",
    "ts_covariance",
    "ts_arg_max",
    "ts_arg_min",
    "ts_av_diff",
    "ts_max",
    "ts_min",
    "ts_scale",
    "ts_ir",
    "ts_skewness",
    "ts_kurtosis",
    "group_rank",
    "group_neutralize",
    "group_mean",
    "group_zscore",
    "group_scale",
    "group_sum",
    "group_max",
    "group_min",
    "group_cartesian_product",
    "vec_avg",
    "vec_sum",
)


def operator_reference(operators: list[dict[str, Any]]) -> dict[str, str]:
    """Return {name: definition} for the common operators present on the platform."""
    wanted = set(COMMON_OPERATORS)
    reference: dict[str, str] = {}
    for item in operators:
        name = str(item.get("name") or "")
        if name not in wanted:
            continue
        definition = str(item.get("definition") or "").replace("\n", " ").strip()
        if definition:
            reference[name] = definition[:200]
    return reference
