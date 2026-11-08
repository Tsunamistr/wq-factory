"""Compact operator reference for the Engineer agent.

The platform returns full definitions for every operator. Sending all of them
to the LLM is wasteful, but sending only names leads to arity mistakes such as
``hump(x, 0.02)`` or ``bucket(rank(x))``. This module keeps the signatures of
the operators that appear in almost every alpha.
"""

from __future__ import annotations

import json

from typing import Any

from ..config import Config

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


def local_operator_catalog(config: Config) -> list[dict[str, Any]]:
    """Read the operator catalog downloaded under ``data/cache/operators.json``.

    The platform cache wrapper stores ``{"_cached_at": ..., "value": [...]}``.
    This is used as an offline fallback when the platform operator endpoint is
    unavailable, so bulk generation can still validate arity locally.
    """
    path = config.data_dir / "cache" / "operators.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    value = payload.get("value") if isinstance(payload, dict) else payload
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict) and item.get("name")]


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
