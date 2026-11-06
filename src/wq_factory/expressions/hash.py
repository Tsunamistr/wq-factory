"""Expression normalization and deduplication keys."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ..utils.json import canonical_json

_WHITESPACE = re.compile(r"\s+")


def normalize_expression(expression: str) -> str:
    """Normalize whitespace without changing semantics."""
    normalized = _WHITESPACE.sub(" ", str(expression or "").strip())
    return normalized


def canonical_settings(settings: dict[str, Any]) -> str:
    return canonical_json(settings or {})


def expression_hash(expression: str, settings: dict[str, Any]) -> str:
    payload = f"{normalize_expression(expression)}\n{canonical_settings(settings)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def simulation_idempotency_key(expression: str, settings: dict[str, Any]) -> str:
    return "sim:" + expression_hash(expression, settings)
