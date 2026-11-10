"""Cross-worker research leases.

Two research producers run in parallel. A lease guarantees that they never
work on the same dataset/region/delay/universe at the same time, and a short
cooldown stops them from immediately revisiting a dataset another worker just
finished.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from ..config import Config
from ..utils.time import utc_now, utc_now_iso
from .connection import connection, row_to_dict, transaction


def _key(
    dataset_id: str,
    region: str,
    delay: int | None,
    universe: str | None,
) -> tuple[str, str, int, str]:
    return (
        str(dataset_id),
        str(region or "").upper(),
        int(delay or 0),
        str(universe or ""),
    )


def release_expired(config: Config) -> int:
    with transaction(config) as conn:
        cursor = conn.execute(
            "DELETE FROM research_leases WHERE expires_at <= ?",
            (utc_now_iso(),),
        )
        return int(cursor.rowcount or 0)


def acquire_lease(
    config: Config,
    worker: str,
    dataset_id: str,
    region: str,
    delay: int | None,
    universe: str | None,
    ttl_seconds: int = 1800,
    *,
    refresh_existing: bool = True,
) -> bool:
    dataset_id, region, delay, universe = _key(dataset_id, region, delay, universe)
    now = utc_now()
    now_iso = now.isoformat(timespec="seconds")
    expires = (now + timedelta(seconds=max(60, int(ttl_seconds)))).isoformat(
        timespec="seconds"
    )
    with transaction(config) as conn:
        conn.execute("DELETE FROM research_leases WHERE expires_at <= ?", (now_iso,))
        existing = conn.execute(
            "SELECT id, worker FROM research_leases "
            "WHERE dataset_id = ? AND region = ? AND delay = ? AND universe = ?",
            (dataset_id, region, delay, universe),
        ).fetchone()
        if existing:
            if not refresh_existing or str(existing["worker"]) != worker:
                return False
            conn.execute(
                "UPDATE research_leases SET created_at = ?, expires_at = ? WHERE id = ?",
                (now_iso, expires, existing["id"]),
            )
            return True
        conn.execute(
            "INSERT INTO research_leases("
            "id, worker, dataset_id, region, delay, universe, created_at, expires_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"L-{uuid.uuid4().hex[:10]}",
                worker,
                dataset_id,
                region,
                delay,
                universe,
                now_iso,
                expires,
            ),
        )
        return True


def release_lease(
    config: Config,
    worker: str,
    dataset_id: str,
    region: str,
    delay: int | None,
    universe: str | None,
) -> None:
    dataset_id, region, delay, universe = _key(dataset_id, region, delay, universe)
    with transaction(config) as conn:
        conn.execute(
            "DELETE FROM research_leases "
            "WHERE worker = ? AND dataset_id = ? AND region = ? AND delay = ? "
            "AND universe = ?",
            (worker, dataset_id, region, delay, universe),
        )


def active_leases(config: Config) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT * FROM research_leases WHERE expires_at > ? ORDER BY created_at",
            (utc_now_iso(),),
        ).fetchall()
    return [row_to_dict(row) or {} for row in rows]


def recently_researched(
    config: Config,
    dataset_id: str,
    region: str,
    minutes: int = 120,
) -> bool:
    """True when any worker produced candidates for this key recently."""
    if minutes <= 0:
        return False
    cutoff = (utc_now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    with connection(config) as conn:
        row = conn.execute(
            "SELECT 1 FROM expression_candidates "
            "WHERE dataset_id = ? AND region = ? AND created_at >= ? LIMIT 1",
            (str(dataset_id), str(region or "").upper(), cutoff),
        ).fetchone()
    return row is not None
