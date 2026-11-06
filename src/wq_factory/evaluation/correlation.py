"""Correlation helpers."""

from __future__ import annotations

from typing import Any


def summarize(data: dict[str, Any] | None) -> dict[str, Any]:
    if not data:
        return {"max": None, "min": None, "count": 0, "records": []}
    records = data.get("records") or []
    return {
        "max": data.get("max"),
        "min": data.get("min"),
        "count": len(records),
        "records": records,
        "schema": data.get("schema"),
    }


def passes(summary: dict[str, Any], threshold: float) -> bool:
    value = summary.get("max")
    if value is None:
        return False
    try:
        return float(value) <= threshold
    except (TypeError, ValueError):
        return False
