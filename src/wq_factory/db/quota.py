"""Simulation quota snapshots."""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..utils.time import utc_now_iso


def save_quota(config: Config, quota: dict[str, Any] | None, source: str = "simulation") -> None:
    if not quota:
        return
    def as_int(value: Any) -> int | None:
        try:
            return int(float(value)) if value is not None else None
        except (TypeError, ValueError):
            return None

    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO quota_snapshots(limit_value, remaining, reset_seconds, source, captured_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                as_int(quota.get("limit")),
                as_int(quota.get("remaining")),
                as_int(quota.get("reset")),
                source,
                utc_now_iso(),
            ),
        )


def latest_quota(config: Config) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT * FROM quota_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row_to_dict(row)


def quota_history(config: Config, limit: int = 20) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT * FROM quota_snapshots ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [row_to_dict(row) for row in rows]
