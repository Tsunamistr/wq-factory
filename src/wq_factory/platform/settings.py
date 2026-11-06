"""Simulation settings normalization."""

from __future__ import annotations

from typing import Any

from ..config import Config

_CAMEL_MAP = {
    "instrument_type": "instrumentType",
    "region": "region",
    "universe": "universe",
    "delay": "delay",
    "decay": "decay",
    "neutralization": "neutralization",
    "truncation": "truncation",
    "pasteurization": "pasteurization",
    "unit_handling": "unitHandling",
    "nan_handling": "nanHandling",
    "max_trade": "maxTrade",
    "language": "language",
    "visualization": "visualization",
    "test_period": "testPeriod",
    "selection_handling": "selectionHandling",
    "selection_limit": "selectionLimit",
    "component_activation": "componentActivation",
}

_CAMEL_KEYS = set(_CAMEL_MAP.values())


def canonical_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Return platform-style settings with camelCase keys."""
    result: dict[str, Any] = {}
    for key, value in (settings or {}).items():
        camel = _CAMEL_MAP.get(key, key)
        if camel in _CAMEL_KEYS or camel in _CAMEL_MAP.values():
            result[camel] = value
    return {key: value for key, value in result.items() if value is not None}


def merge_settings(config: Config, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(config.simulation_defaults)
    base.update(overrides or {})
    return canonical_settings(base)


def to_snake(settings: dict[str, Any]) -> dict[str, Any]:
    reverse = {value: key for key, value in _CAMEL_MAP.items()}
    return {reverse.get(key, key): value for key, value in (settings or {}).items()}
