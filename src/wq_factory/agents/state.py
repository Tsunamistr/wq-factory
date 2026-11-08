"""Read and clean direct-agent heartbeat files.

The direct runner writes ``agent_state-<pid>-<thread>.json``. A file is only
valid while its process is alive. Orphan files from killed or restarted
processes used to accumulate and made the dashboard/health panel look like
dozens of agents were running for hours.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from ..config import Config
from ..utils.time import parse_iso, utc_now

_PATTERN = re.compile(r"^agent_state-(\d+)(?:-(.+))?$")


def parse_agent_state_path(path: Path) -> tuple[int | None, str | None]:
    match = _PATTERN.match(path.stem)
    if not match:
        return None, None
    pid = int(match.group(1))
    thread = match.group(2) or None
    return pid, thread


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def cleanup_agent_states(config: Config) -> int:
    """Delete heartbeat files whose process is no longer alive."""
    removed = 0
    for path in config.data_dir.glob("agent_state-*.json"):
        pid, _ = parse_agent_state_path(path)
        if pid is None or pid_alive(pid):
            continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def cleanup_pid_states(pid: int, data_dir: str | Path | None = None) -> int:
    """Delete heartbeat files belonging to one process (used at exit)."""
    removed = 0
    directory = Path(data_dir) if data_dir else Path("data")
    for path in directory.glob(f"agent_state-{pid}-*.json"):
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def read_agent_states(
    config: Config,
    *,
    live_only: bool = True,
    cleanup: bool = True,
) -> list[dict[str, Any]]:
    """Return heartbeat states, newest first, one per (pid, thread)."""
    now = utc_now()
    states: dict[tuple[int, str | None], dict[str, Any]] = {}
    for path in config.data_dir.glob("agent_state-*.json"):
        pid, thread = parse_agent_state_path(path)
        if pid is None:
            continue
        alive = pid_alive(pid)
        if not alive:
            if cleanup:
                try:
                    path.unlink()
                except OSError:
                    pass
            if live_only:
                continue
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if not isinstance(state, dict):
            continue
        started = parse_iso(state.get("started_at"))
        updated = parse_iso(state.get("updated_at"))
        state["pid"] = str(pid)
        state["thread"] = thread
        state["alive"] = alive
        state["age_seconds"] = (
            (now - started).total_seconds() if started else None
        )
        state["idle_seconds"] = (
            (now - updated).total_seconds() if updated else None
        )
        key = (pid, thread)
        existing = states.get(key)
        if existing is None or str(state.get("updated_at") or "") >= str(
            existing.get("updated_at") or ""
        ):
            states[key] = state
    return sorted(
        states.values(),
        key=lambda item: str(item.get("updated_at") or ""),
        reverse=True,
    )
