"""Data field scouting for a dataset."""

from __future__ import annotations

import threading
import time
from typing import Any

from ..config import Config
from ..platform.client import PlatformClient

# Metadata / identifier fields that have high coverage but no signal. They
# otherwise win the coverage ranking and produce meaningless ratios such as
# annual_reporting_currency_code / annual_fiscal_month_number.
_NON_SIGNAL_TOKENS = {
    "currency",
    "curr",
    "crncy",
    "iso",
    "fiscal",
    "reporting",
    "period",
    "date",
    "month",
    "dt",
    "time",
    "timestamp",
    "code",
    "flag",
    "exchange",
    "country",
    "sector",
    "industry",
    "region",
    "name",
    "description",
    "type",
    "id",
}


def signal_fields(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop metadata/identifier fields, keeping at least two if possible."""
    kept = [
        field
        for field in fields
        if not (
            set(str(field.get("id") or "").lower().split("_"))
            & _NON_SIGNAL_TOKENS
        )
    ]
    return kept if len(kept) >= 2 else list(fields)


_FIELD_CACHE: dict[tuple, tuple[float, list[dict[str, Any]]]] = {}
_FIELD_CACHE_LOCK = threading.Lock()
_FIELD_CACHE_TTL = 3600.0


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def field_score(field: dict[str, Any]) -> float:
    coverage = _num(field.get("coverage"))
    date_coverage = _num(field.get("dateCoverage"))
    alpha_count = _num(field.get("alphaCount"))
    user_count = _num(field.get("userCount"))
    return round(
        0.50 * min(coverage, 1.0)
        + 0.20 * min(date_coverage, 1.0)
        + 0.30 * (1.0 - min(alpha_count / 500.0, 1.0))
        - 0.10 * min(user_count / 100.0, 1.0),
        4,
    )


def scan_fields(
    config: Config,
    *,
    dataset_id: str,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    data_type: str = "MATRIX",
    limit: int = 50,
) -> list[dict[str, Any]]:
    key = (dataset_id, region.upper(), int(delay), universe, data_type, int(limit))
    with _FIELD_CACHE_LOCK:
        cached = _FIELD_CACHE.get(key)
        if cached and time.time() - cached[0] < _FIELD_CACHE_TTL:
            return [dict(item) for item in cached[1]]
    client = PlatformClient.from_config(config)
    rows: list[dict[str, Any]] = []
    offset = 0
    while len(rows) < limit:
        page_size = min(50, limit - len(rows))
        payload = client.get_datafields(
            instrument_type="EQUITY",
            region=region,
            delay=delay,
            universe=universe,
            dataset_id=dataset_id,
            data_type=data_type,
            limit=page_size,
            offset=offset,
        )
        results = payload.get("results") or []
        if not results:
            break
        for field in results:
            rows.append(
                {
                    "id": field.get("id"),
                    "description": field.get("description"),
                    "dataset_id": (field.get("dataset") or {}).get("id") or dataset_id,
                    "dataset_name": (field.get("dataset") or {}).get("name"),
                    "type": field.get("type"),
                    "region": field.get("region"),
                    "delay": field.get("delay"),
                    "universe": field.get("universe"),
                    "coverage": _num(field.get("coverage")),
                    "date_coverage": _num(field.get("dateCoverage")),
                    "alpha_count": int(_num(field.get("alphaCount"))),
                    "user_count": int(_num(field.get("userCount"))),
                    "pyramid_multiplier": _num(field.get("pyramidMultiplier"), 1.0),
                    "score": field_score(field),
                }
            )
        offset += len(results)
        if len(results) < page_size:
            break
    rows.sort(key=lambda item: item["score"], reverse=True)
    result = rows[:limit]
    with _FIELD_CACHE_LOCK:
        _FIELD_CACHE[key] = (time.time(), [dict(item) for item in result])
    return result
