"""Runtime controls written by the Strategy Director.

The Director is the system's coordination agent.  Before the simulation quota
is exhausted it can slow the factory down (cap batch concurrency, pause research
or SuperAlpha).  When the quota is full the deterministic QUOTA_HOLD takes over
and hard-stops all quota-consuming work; the Director cannot override that.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from ..config import Config

STATE_FILE = "director_state.json"
DEFAULT_RUNTIME: dict[str, Any] = {
    "quota_mode": "normal",
    "batch_concurrency_cap": None,
    "research_enabled": True,
    "superalpha_enabled": True,
    "reason": "default",
}
_CACHE: dict[str, tuple[float, float, dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 30.0


def _path(config: Config):
    return config.data_dir / STATE_FILE


def read_state(config: Config) -> dict[str, Any]:
    path = _path(config)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    key = str(config.root)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached and now - cached[0] < _CACHE_TTL and cached[1] == mtime:
            return cached[2]
    payload: dict[str, Any] = {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            payload = data
    except (OSError, ValueError):
        payload = {}
    runtime = dict(DEFAULT_RUNTIME)
    runtime.update(payload.get("runtime") or {})
    result = {
        "updated_at": payload.get("updated_at"),
        "focus": payload.get("focus"),
        "reason": payload.get("reason"),
        "quota_recommendation": payload.get("quota_recommendation"),
        "runtime": runtime,
    }
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), mtime, result)
    return result


def write_state(
    config: Config,
    *,
    runtime: dict[str, Any],
    focus: str | None = None,
    reason: str | None = None,
    updated_at: str | None = None,
    quota_recommendation: str | None = None,
) -> dict[str, Any]:
    merged = dict(DEFAULT_RUNTIME)
    merged.update(runtime or {})
    payload = {
        "updated_at": updated_at,
        "focus": focus,
        "reason": reason,
        "quota_recommendation": quota_recommendation,
        "runtime": merged,
    }
    path = _path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    key = str(config.root)
    with _CACHE_LOCK:
        _CACHE.pop(key, None)
    return payload


def runtime(config: Config) -> dict[str, Any]:
    return read_state(config).get("runtime") or dict(DEFAULT_RUNTIME)


def batch_concurrency_cap(config: Config) -> int | None:
    value = runtime(config).get("batch_concurrency_cap")
    try:
        cap = int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    if cap is None:
        return None
    return max(1, min(cap, 8))


def research_enabled(config: Config) -> bool:
    return bool(runtime(config).get("research_enabled", True))


def superalpha_enabled(config: Config) -> bool:
    return bool(runtime(config).get("superalpha_enabled", True))


def is_hold(config: Config) -> bool:
    return str(runtime(config).get("quota_mode") or "").lower() == "hold"
