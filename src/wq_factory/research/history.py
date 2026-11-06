"""Factor history and near-duplicate family detection."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict
from ..expressions.validate import identifiers

_NUMBER = re.compile(r"\b\d+(?:\.\d+)?\b")


def expression_family(expression: str, operator_names: set[str]) -> str:
    """Normalize a factor to its structural family.

    Field names become F, numeric parameters become N, operators are kept.
    Example: ts_zscore((assets - debt_lt) / assets, 30)
          -> ts_zscore((F - F) / F, N)
    """
    text = _NUMBER.sub("N", expression or "")
    for token in sorted(identifiers(text), key=len, reverse=True):
        if token not in operator_names:
            text = re.sub(rf"\b{re.escape(token)}\b", "F", text)
    return re.sub(r"\s+", " ", text).strip()


def factor_history(
    config: Config,
    operator_names: set[str],
    *,
    limit: int = 30,
    dataset_id: str | None = None,
) -> list[dict[str, Any]]:
    query = """
        SELECT c.expression, c.source, c.dataset_id, c.status AS candidate_status,
               a.tier, a.decision_reason, e.sharpe, e.fitness, e.turnover
        FROM expression_candidates c
        LEFT JOIN alphas a ON a.id = c.alpha_id
        LEFT JOIN evaluations e ON e.alpha_id = a.id
        {where}
        ORDER BY c.created_at DESC
        LIMIT ?
    """
    where = "WHERE c.dataset_id = ?" if dataset_id else ""
    params: tuple[Any, ...] = (dataset_id, limit) if dataset_id else (limit,)
    with connection(config) as conn:
        rows = conn.execute(query.format(where=where), params).fetchall()
    history = []
    for row in rows:
        item = row_to_dict(row) or {}
        item["family"] = expression_family(str(item.get("expression") or ""), operator_names)
        history.append(item)
    return history


def saturated_families(
    history: list[dict[str, Any]],
    *,
    min_count: int = 5,
    max_avg_sharpe: float = 1.0,
    limit: int = 10,
) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in history:
        groups[str(item.get("family"))].append(item)
    results = []
    for family, items in groups.items():
        if len(items) < min_count:
            continue
        evaluated = [item for item in items if item.get("tier")]
        avg_sharpe = (
            sum(float(item.get("sharpe") or 0) for item in evaluated) / len(evaluated)
            if evaluated
            else 0.0
        )
        submittable = sum(1 for item in evaluated if item.get("tier") in {"A", "B"})
        if submittable > 0 or avg_sharpe >= max_avg_sharpe:
            continue
        results.append(
            {
                "family": family,
                "count": len(items),
                "evaluated": len(evaluated),
                "avg_sharpe": round(avg_sharpe, 3),
                "submittable": submittable,
                "example": items[0].get("expression"),
                "reason": items[0].get("decision_reason"),
            }
        )
    results.sort(key=lambda item: item["count"], reverse=True)
    return results[:limit]
