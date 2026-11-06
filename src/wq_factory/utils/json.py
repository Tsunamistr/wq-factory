"""JSON helpers with stable serialization."""

from __future__ import annotations

import json
from typing import Any


def canonical_json(value: Any) -> str:
    """Stable JSON used for hashing and idempotency keys."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def loads(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default
