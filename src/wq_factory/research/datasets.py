"""Platform dataset browser.

The research matrix is intentionally small, but the platform exposes hundreds
of datasets per region.  This module lists them directly from
``GET /data-sets`` so a researcher (or the idea template compiler) can pick a
dataset without waiting for it to appear in the local matrix.
"""

from __future__ import annotations

import math
from typing import Any

from ..config import Config
from ..platform.client import PlatformClient


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _name(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or value.get("id") or "")
    return str(value or "")


def _score(dataset: dict[str, Any]) -> float:
    coverage = min(_num(dataset.get("coverage")), 1.0)
    date_coverage = min(_num(dataset.get("dateCoverage")), 1.0)
    field_count = _num(dataset.get("fieldCount"))
    alpha_count = _num(dataset.get("alphaCount"))
    user_count = _num(dataset.get("userCount"))
    pyramid = _num(dataset.get("pyramidMultiplier"), 1.0)
    return round(
        0.35 * coverage
        + 0.20 * date_coverage
        + 0.15 * min(field_count / 50.0, 1.0)
        + 0.15 * min(pyramid / 2.0, 1.0)
        - 0.10 * min(math.log1p(alpha_count) / 12.0, 1.0)
        - 0.05 * min(math.log1p(user_count) / 10.0, 1.0),
        4,
    )


def list_platform_datasets(
    config: Config,
    *,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    search: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return normalized datasets, ranked by coverage/crowding/freshness."""
    payload = PlatformClient.from_config(config).get_datasets(
        instrument_type="EQUITY",
        region=region,
        delay=delay,
        universe=universe,
    )
    needle = str(search or "").strip().lower()
    rows: list[dict[str, Any]] = []
    for dataset in payload.get("results") or []:
        dataset_id = str(dataset.get("id") or "")
        if not dataset_id:
            continue
        category = _name(dataset.get("category"))
        subcategory = _name(dataset.get("subcategory"))
        haystack = " ".join(
            (
                dataset_id,
                str(dataset.get("name") or ""),
                category,
                subcategory,
                str(dataset.get("description") or ""),
            )
        ).lower()
        if needle and needle not in haystack:
            continue
        rows.append(
            {
                "dataset_id": dataset_id,
                "name": dataset.get("name") or dataset_id,
                "category": category,
                "subcategory": subcategory,
                "description": str(dataset.get("description") or "")[:500],
                "region": region,
                "delay": delay,
                "universe": universe,
                "field_count": int(_num(dataset.get("fieldCount"))),
                "alpha_count": int(_num(dataset.get("alphaCount"))),
                "user_count": int(_num(dataset.get("userCount"))),
                "coverage": round(_num(dataset.get("coverage")), 4),
                "date_coverage": round(_num(dataset.get("dateCoverage")), 4),
                "pyramid_multiplier": _num(dataset.get("pyramidMultiplier"), 1.0),
                "score": _score(dataset),
            }
        )
    rows.sort(key=lambda item: item["score"], reverse=True)
    return rows[: max(1, int(limit))]
