"""Budget tracking for simulations and exploration."""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..db.connection import connection, transaction
from ..db.quota import latest_quota
from ..utils.json import dumps
from ..utils.time import date_local, utc_now_iso


def _today() -> str:
    return date_local()


def simulation_count_today(config: Config) -> int:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(units), 0) AS n FROM budget_ledger "
            "WHERE scope = 'daily' AND scope_id = ? AND action = 'simulation'",
            (_today(),),
        ).fetchone()
        return int(row["n"] or 0)


def exploration_count_today(config: Config) -> int:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(units), 0) AS n FROM budget_ledger "
            "WHERE scope = 'exploration' AND scope_id = ? AND action = 'simulation'",
            (_today(),),
        ).fetchone()
        return int(row["n"] or 0)


def daily_limit(config: Config) -> int:
    return int(config.get("research.daily_simulation_budget", 200) or 0)


def effective_remaining(config: Config) -> int | None:
    """Platform-reported remaining quota is authoritative; local is a fallback."""
    snapshot = latest_quota(config)
    if snapshot and snapshot.get("remaining") is not None:
        return max(0, int(snapshot["remaining"]))
    limit = daily_limit(config)
    if limit > 0:
        return max(0, limit - simulation_count_today(config))
    return None


def can_run(config: Config, units: int) -> bool:
    remaining = effective_remaining(config)
    if remaining is None:
        return True
    return remaining >= units


def record_simulation(
    config: Config,
    units: int,
    *,
    direction_id: str | None = None,
    is_exploration: bool = False,
) -> None:
    if units <= 0:
        return
    now = utc_now_iso()
    today = _today()
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO budget_ledger(scope, scope_id, action, units, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "daily",
                today,
                "simulation",
                units,
                dumps({"direction_id": direction_id, "is_exploration": is_exploration}),
                now,
            ),
        )
        if is_exploration:
            conn.execute(
                """
                INSERT INTO budget_ledger(scope, scope_id, action, units, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("exploration", today, "simulation", units, dumps({"direction_id": direction_id}), now),
            )
        if direction_id:
            conn.execute(
                """
                INSERT INTO budget_ledger(scope, scope_id, action, units, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("direction", direction_id, "simulation", units, dumps({"is_exploration": is_exploration}), now),
            )


def status(config: Config) -> dict[str, Any]:
    limit = daily_limit(config)
    used = simulation_count_today(config)
    snapshot = latest_quota(config)
    platform_remaining = None
    platform_limit = None
    if snapshot:
        platform_remaining = snapshot.get("remaining")
        platform_limit = snapshot.get("limit_value")
    return {
        "date": _today(),
        "limit": limit,
        "used": used,
        "remaining": max(0, limit - used) if limit > 0 else None,
        "effective_remaining": effective_remaining(config),
        "platform_limit": platform_limit,
        "platform_remaining": platform_remaining,
        "exploration_used": exploration_count_today(config),
        "exploration_ratio": float(config.get("research.exploration_budget", 0.2)),
    }
