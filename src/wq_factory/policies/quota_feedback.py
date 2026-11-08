"""Quota feedback and cooperative holds.

The platform simulation quota is the scarce resource.  This module turns the
existing budget/quota snapshots into one small JSON state file that agents can
read, and a ``data/QUOTA_HOLD`` marker that simulation/research workers respect.

Design notes:

* the state file is advisory feedback for agents and the dashboard;
* the hold marker is enforced by the scheduler and simulation workers;
* the hold is released automatically when the quota cycle resets or when the
  remaining quota recovers above ``quota.resume_floor``;
* check/submission workers are not paused: they do not consume simulation
  quota, and keeping them alive drains existing work.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ..config import Config
from ..db.quota import latest_quota
from ..policies import budget, quota
from ..utils.time import DEFAULT_TZ, parse_iso, utc_now, utc_now_iso

STATE_FILE = "quota_state.json"
HOLD_FILE = "QUOTA_HOLD"


def _paths(config: Config):
    return config.data_dir / STATE_FILE, config.data_dir / HOLD_FILE


def _read_json(path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _cst(value: Any) -> str | None:
    parsed = parse_iso(value)
    if parsed is None:
        return None
    return parsed.astimezone(DEFAULT_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _thresholds(config: Config, daily_limit: int | None) -> tuple[int, int]:
    floor = int(config.get("quota.hold_floor", 50))
    resume = int(config.get("quota.resume_floor", 100))
    try:
        limit = int(daily_limit or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit > 0:
        floor = min(floor, max(1, int(limit * 0.02)))
        resume = min(resume, max(floor + 1, int(limit * 0.05)))
    return max(1, floor), max(2, resume)


def build_state(config: Config) -> dict[str, Any]:
    """Read-only quota feedback payload (safe for agents and health checks)."""
    budget_state = budget.status(config)
    cycle = quota.status(config)
    snapshot = latest_quota(config) or {}
    _, hold_path = _paths(config)
    hold_payload = _read_json(hold_path)
    hold = hold_path.exists()
    remaining = budget_state.get("effective_remaining")
    floor, resume = _thresholds(config, budget_state.get("limit"))
    if hold:
        recommendation = "hold"
    elif remaining is not None and remaining <= 0:
        recommendation = "exhausted"
    elif remaining is not None and remaining <= floor:
        recommendation = "hold_next"
    elif remaining is not None and remaining <= resume:
        recommendation = "slow"
    else:
        recommendation = "continue"
    return {
        "updated_at_cst": utc_now().astimezone(DEFAULT_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "cycle_key": cycle.get("cycle_key"),
        "cycle_start_cst": _cst(cycle.get("cycle_start")),
        "cycle_end_cst": _cst(cycle.get("cycle_end")),
        "seconds_to_reset": cycle.get("seconds_to_reset"),
        "cutoff_at_cst": _cst(cycle.get("cutoff_at")),
        "daily_limit": budget_state.get("limit"),
        "used": budget_state.get("used"),
        "remaining": budget_state.get("remaining"),
        "effective_remaining": remaining,
        "platform_limit": snapshot.get("limit_value") or budget_state.get("platform_limit"),
        "platform_remaining": snapshot.get("remaining") if snapshot else budget_state.get("platform_remaining"),
        "exploration_used": budget_state.get("exploration_used"),
        "hold": hold,
        "hold_reason": hold_payload.get("reason") if hold else None,
        "hold_since_cst": _cst(hold_payload.get("held_at")) if hold else None,
        "hold_cycle_key": hold_payload.get("cycle_key") if hold else None,
        "hold_floor": floor,
        "resume_floor": resume,
        "recommendation": recommendation,
    }


def hold_active(config: Config) -> bool:
    _, hold_path = _paths(config)
    return hold_path.exists()


def hold_info(config: Config) -> dict[str, Any]:
    _, hold_path = _paths(config)
    return _read_json(hold_path)


def _write_hold(config: Config, *, cycle_key: str | None, remaining: int | None) -> None:
    _, hold_path = _paths(config)
    hold_path.parent.mkdir(parents=True, exist_ok=True)
    hold_path.write_text(
        json.dumps(
            {
                "reason": "quota_low",
                "cycle_key": cycle_key,
                "remaining": remaining,
                "held_at": utc_now_iso(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def release(config: Config) -> None:
    _, hold_path = _paths(config)
    try:
        hold_path.unlink(missing_ok=True)
    except OSError:
        pass


def sync(config: Config) -> dict[str, Any]:
    """Reconcile the hold marker and persist the agent-facing state file."""
    state = build_state(config)
    _, hold_path = _paths(config)
    remaining = state.get("effective_remaining")
    floor, resume = _thresholds(config, state.get("daily_limit"))
    current_cycle = state.get("cycle_key")
    if hold_path.exists():
        held = _read_json(hold_path)
        held_cycle = held.get("cycle_key")
        if held_cycle and current_cycle and held_cycle != current_cycle:
            release(config)
        elif remaining is not None and remaining > resume:
            release(config)
    elif remaining is not None and remaining <= floor:
        _write_hold(config, cycle_key=current_cycle, remaining=remaining)

    state = build_state(config)
    state_path, _ = _paths(config)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(state_path.name + ".tmp")
    try:
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(state_path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return state


def reset_time(config: Config) -> datetime | None:
    """Convenience helper for callers that only need the reset timestamp."""
    return quota.reset_at(config)
