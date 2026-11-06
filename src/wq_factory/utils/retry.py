"""Retry/backoff helpers."""

from __future__ import annotations

import random


def backoff_delay(attempt: int, base: float = 1.0, cap: float = 60.0, jitter: bool = True) -> float:
    """Exponential backoff with optional jitter. attempt is 1-based."""
    delay = min(cap, base * (2 ** max(0, attempt - 1)))
    if jitter:
        delay = delay * (0.5 + random.random() * 0.5)
    return delay
