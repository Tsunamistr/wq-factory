"""Small on-disk cache for platform metadata that changes rarely.

Operators, dataset metadata and field catalogs are large and almost static.
Fetching them every cycle wastes platform rate limit and agent tokens, so they
are stored under data/cache and refreshed after a TTL.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any


def _path(cache_dir: Path, name: str) -> Path:
    safe = "".join(char if char.isalnum() or char in "._-" else "_" for char in name)
    return cache_dir / safe


def read_cache(cache_dir: Path | None, name: str, max_age_seconds: float) -> Any | None:
    if cache_dir is None or max_age_seconds <= 0:
        return None
    path = _path(cache_dir, name)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        cached_at = float(payload.get("_cached_at") or 0)
    except (TypeError, ValueError):
        return None
    if time.time() - cached_at > max_age_seconds:
        return None
    return payload.get("value")


def write_cache(cache_dir: Path | None, name: str, value: Any) -> None:
    if cache_dir is None:
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _path(cache_dir, name)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps({"_cached_at": time.time(), "value": value}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def cache_key(*parts: Any) -> str:
    raw = "|".join(str(part) for part in parts)
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    return f"{raw[:80]}_{digest}"
