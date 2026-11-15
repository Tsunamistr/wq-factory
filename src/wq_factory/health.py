"""System health checks and the periodic 'doctor' employee."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

from .agents.runner import AgentRunner
from .agents.state import read_agent_states
from .config import Config
from .db.candidates import status_counts as candidate_counts
from .db.connection import connection, transaction
from .db.quota import latest_quota
from .logging import get_logger
from .notifications import alert
from .policies import quota_feedback
from .utils.json import dumps
from .utils.time import date_local, parse_iso, utc_now, utc_now_iso

logger = get_logger("health")

RESTART_COOLDOWN_SECONDS = 600
WAL_TRUNCATE_THRESHOLD_BYTES = 2 * 1024**3


def _job_counts(config: Config) -> dict[str, dict[str, int]]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT job_type, status, COUNT(*) AS n FROM jobs GROUP BY job_type, status"
        ).fetchall()
    result: dict[str, dict[str, int]] = {}
    for row in rows:
        job_type = str(row["job_type"])
        result.setdefault(job_type, {})[str(row["status"])] = int(row["n"])
    return result


def _alpha_counts(config: Config) -> dict[str, int]:
    with connection(config) as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS n FROM alphas GROUP BY status").fetchall()
    return {str(row["status"]): int(row["n"]) for row in rows}


def _recent_check_failures(config: Config, hours: int = 24) -> int:
    cutoff = (utc_now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    with connection(config) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs "
            "WHERE job_type = 'CHECK' AND status = 'FAILED' AND created_at >= ?",
            (cutoff,),
        ).fetchone()
    return int(row["n"] or 0)


def _last_sim_job_at(config: Config) -> str | None:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT MAX(created_at) AS t FROM jobs WHERE job_type LIKE 'SIMULATE%'"
        ).fetchone()
    return row["t"] if row else None


def _simulated_without_eval(config: Config) -> int:
    with connection(config) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n FROM alphas a
            WHERE a.status = 'SIMULATED'
              AND NOT EXISTS (SELECT 1 FROM evaluations e WHERE e.alpha_id = a.id)
            """
        ).fetchone()
    return int(row["n"] or 0)


def _service_active() -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "wq-factory"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.stdout.strip() == "active"
    except Exception:
        return False


def _tick_age_seconds(config: Config) -> float | None:
    state_path = config.data_dir / "scheduler_state.json"
    if not state_path.exists():
        return None
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    last_tick = parse_iso(state.get("last_tick_at"))
    if last_tick is None:
        return None
    return (utc_now() - last_tick).total_seconds()


def _disk_facts(config: Config) -> dict[str, Any]:
    """Report root filesystem usage and the size of the SQLite WAL file."""
    try:
        usage = os.statvfs(config.db_path.parent)
        total = usage.f_frsize * usage.f_blocks
        free = usage.f_frsize * usage.f_bavail
        used = total - usage.f_frsize * usage.f_bfree
    except OSError:
        total = free = used = 0
    wal_path = Path(str(config.db_path) + "-wal")
    wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
    return {
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": free,
        "used_pct": round(used / total * 100, 1) if total else 0,
        "wal_bytes": wal_bytes,
    }


def _agent_run_states(config: Config) -> list[dict[str, Any]]:
    """Return live agent heartbeats and delete orphan files.

    The direct runner writes ``agent_state-<pid>-<thread>.json``. Files whose
    PID is dead are leftovers from a killed/restarted process and must not be
    reported as running agents.
    """
    return read_agent_states(config, live_only=True, cleanup=True)


def _osmosis_facts(config: Config) -> dict[str, Any]:
    """Local view of the Osmosis maintenance state (no network calls)."""
    path = config.data_dir / "osmosis_state.json"
    if not path.exists():
        return {"present": False}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"present": False}
    scopes = state.get("scopes") or {}
    invalid = [
        scope
        for scope, entry in scopes.items()
        if int(entry.get("points") or 0) != 100_000 or len(entry.get("ids") or {}) < 10
    ]
    last = parse_iso(state.get("last_run_at"))
    return {
        "present": True,
        "enabled": bool(config.get("osmosis.enabled", True)),
        "last_run_at": state.get("last_run_at"),
        "age_days": (utc_now() - last).days if last else None,
        "status": state.get("last_status"),
        "scopes": len(scopes),
        "invalid_scopes": invalid,
    }


def collect_facts(config: Config) -> dict[str, Any]:
    jobs = _job_counts(config)
    candidates = candidate_counts(config)
    alphas = _alpha_counts(config)
    last_sim = _last_sim_job_at(config)
    last_sim_dt = parse_iso(last_sim)
    sim_active = sum(
        jobs.get("SIMULATE_BATCH", {}).get(status, 0)
        + jobs.get("SIMULATE_SINGLE", {}).get(status, 0)
        for status in ("QUEUED", "RUNNING", "WAITING_PLATFORM", "RETRY")
    )
    check_active = sum(
        jobs.get("CHECK", {}).get(status, 0)
        for status in ("QUEUED", "RUNNING", "WAITING_PLATFORM", "RETRY")
    )
    opencode_bin = str(config.get("agents.opencode_bin", "/home/ubuntu/.opencode/bin/opencode"))
    return {
        "time": utc_now_iso(),
        "service_active": _service_active(),
        "tick_age_seconds": _tick_age_seconds(config),
        "paused": (config.data_dir / "PAUSED").exists(),
        "quota_hold": quota_feedback.hold_active(config),
        "quota_state": quota_feedback.build_state(config),
        "opencode_bin": opencode_bin,
        "opencode_exists": os.path.exists(opencode_bin),
        "jobs": jobs,
        "sim_active": sim_active,
        "check_active": check_active,
        "check_failures_recent": _recent_check_failures(config, hours=24),
        "candidates": candidates,
        "alphas": alphas,
        "simulated_without_eval": _simulated_without_eval(config),
        "last_sim_job_at": last_sim,
        "last_sim_age_seconds": (
            (utc_now() - last_sim_dt).total_seconds() if last_sim_dt else None
        ),
        "quota": latest_quota(config),
        "disk": _disk_facts(config),
        "agent_runs": _agent_run_states(config),
        "osmosis": _osmosis_facts(config),
        "agent_budget_seconds": float(config.get("agents.timeout_seconds", 600)),
        "agent_loop_repeat_limit": int(config.get("agents.loop_repeat_limit", 3)),
    }


def determine_issues(facts: dict[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    if not facts["service_active"]:
        issues.append({"severity": "critical", "code": "service_down", "message": "wq-factory is not active"})
    tick_age = facts.get("tick_age_seconds")
    if tick_age is None:
        issues.append({"severity": "warning", "code": "no_tick_state", "message": "scheduler has no last_tick_at"})
    elif tick_age > 900:
        issues.append(
            {"severity": "critical", "code": "scheduler_stale", "message": f"scheduler tick is {int(tick_age)}s old"}
        )
    if not facts.get("opencode_exists"):
        issues.append(
            {"severity": "critical", "code": "opencode_missing", "message": f"opencode binary missing: {facts.get('opencode_bin')}"}
        )
    osmosis = facts.get("osmosis") or {}
    if osmosis.get("present") and osmosis.get("enabled"):
        if osmosis.get("invalid_scopes"):
            issues.append(
                {
                    "severity": "warning",
                    "code": "osmosis_scope_invalid",
                    "message": "Osmosis scope(s) no longer hold 100k over 10 alphas: "
                    + ", ".join(osmosis["invalid_scopes"]),
                }
            )
        age = osmosis.get("age_days")
        if age is not None and age > 10:
            issues.append(
                {
                    "severity": "warning",
                    "code": "osmosis_stale",
                    "message": f"Osmosis maintenance last ran {age} days ago",
                }
            )
    if facts.get("paused"):
        issues.append({"severity": "info", "code": "paused", "message": "scheduler is paused"})

    candidate_new = int((facts.get("candidates") or {}).get("NEW", 0))
    sim_active = int(facts.get("sim_active") or 0)
    last_sim_age = facts.get("last_sim_age_seconds")
    if sim_active == 0 and candidate_new > 0:
        issues.append(
            {"severity": "warning", "code": "sim_starved", "message": f"{candidate_new} NEW candidates but no active simulation jobs"}
        )
    if sim_active == 0 and candidate_new == 0 and last_sim_age is not None and last_sim_age > 900:
        issues.append(
            {
                "severity": "warning",
                "code": "production_stalled",
                "message": (
                    f"no NEW candidates and no simulation activity for "
                    f"{int(last_sim_age)}s; research starvation recovery should expand "
                    "the dataset pool or run idea-first discovery"
                ),
            }
        )
    if facts.get("simulated_without_eval", 0) > 0 and facts.get("check_active", 0) == 0:
        issues.append(
            {
                "severity": "warning",
                "code": "check_starved",
                "message": f"{facts['simulated_without_eval']} simulated alphas without checks",
            }
        )
    quota = facts.get("quota") or {}
    remaining = quota.get("remaining")
    if remaining is not None and int(remaining) < 100:
        issues.append(
            {"severity": "warning", "code": "quota_low", "message": f"only {remaining} simulations remaining"}
        )

    # Disk pressure: the SQLite WAL can grow without bound when checkpoints are
    # blocked, so treat a large WAL as its own warning.
    disk = facts.get("disk") or {}
    free_bytes = int(disk.get("free_bytes") or 0)
    if disk and free_bytes < 3 * 1024**3:
        issues.append(
            {
                "severity": "critical" if free_bytes < 1 * 1024**3 else "warning",
                "code": "disk_low",
                "message": (
                    f"root filesystem only {free_bytes / 1024**3:.1f}G free "
                    f"({disk.get('used_pct')}% used)"
                ),
            }
        )
    wal_bytes = int(disk.get("wal_bytes") or 0)
    if wal_bytes > WAL_TRUNCATE_THRESHOLD_BYTES:
        issues.append(
            {
                "severity": "warning",
                "code": "wal_bloat",
                "message": f"sqlite WAL is {wal_bytes / 1024**3:.1f}G; will truncate on next fix pass",
            }
        )
    failed_recent = int(facts.get("check_failures_recent") or 0)
    if failed_recent > 20:
        issues.append(
            {
                "severity": "warning",
                "code": "check_failures_recent",
                "message": f"{failed_recent} CHECK jobs failed in the last 24h",
            }
        )

    # Agent loop / stuck detection. Each runner writes a per-PID heartbeat on
    # every step; a leftover "running" heartbeat means the run did not finish.
    budget = float(facts.get("agent_budget_seconds") or 600)
    repeat_limit = int(facts.get("agent_loop_repeat_limit") or 3)
    for run in facts.get("agent_runs") or []:
        if str(run.get("status")) != "running":
            continue
        agent = run.get("agent")
        pid = run.get("pid")
        age = run.get("age_seconds")
        idle = run.get("idle_seconds")
        repeat = int(run.get("repeat_count") or 0)
        stale_emitted = False
        if age is not None and age > budget + 180:
            issues.append(
                {
                    "severity": "critical",
                    "code": "agent_run_stale",
                    "message": (
                        f"agent {agent} (pid {pid}) has been running for {int(age)}s "
                        f"(budget {int(budget)}s, step {run.get('steps')}, tool {run.get('last_tool')})"
                    ),
                }
            )
            stale_emitted = True
        elif age is not None and age > budget + 30:
            issues.append(
                {
                    "severity": "warning",
                    "code": "agent_run_over_budget",
                    "message": f"agent {agent} (pid {pid}) exceeded budget: {int(age)}s",
                }
            )
            stale_emitted = True
        if not stale_emitted and idle is not None and idle > 600:
            issues.append(
                {
                    "severity": "warning",
                    "code": "agent_run_idle",
                    "message": f"agent {agent} (pid {pid}) made no progress for {int(idle)}s",
                }
            )
        if not stale_emitted and repeat >= repeat_limit:
            issues.append(
                {
                    "severity": "warning",
                    "code": "agent_loop",
                    "message": (
                        f"agent {agent} (pid {pid}) repeated tool {run.get('last_tool')} "
                        f"{repeat} times"
                    ),
                }
            )
    return issues


def apply_fixes(config: Config, facts: dict[str, Any], issues: list[dict[str, Any]]) -> list[str]:
    actions: list[str] = []
    codes = {issue["code"] for issue in issues}

    # Requeue stale QUEUED candidates with no alpha linkage.
    with transaction(config) as conn:
        cutoff = (utc_now() - timedelta(hours=1)).isoformat(timespec="seconds")
        cursor = conn.execute(
            "UPDATE expression_candidates SET status = 'NEW', updated_at = ? "
            "WHERE status = 'QUEUED' AND alpha_id IS NULL AND updated_at < ?",
            (utc_now_iso(), cutoff),
        )
        if cursor.rowcount:
            actions.append(f"requeued {cursor.rowcount} stale candidates")

    if "wal_bloat" in codes:
        try:
            with connection(config) as conn:
                busy, log_frames, checkpointed = conn.execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)"
                ).fetchone()
            if busy:
                actions.append("wal checkpoint busy (readers active), will retry")
            else:
                actions.append(f"truncated sqlite WAL ({log_frames} frames checkpointed)")
        except Exception as exc:  # pragma: no cover - defensive
            actions.append(f"wal truncate failed: {exc}")

    if "service_down" in codes or "scheduler_stale" in codes or "agent_run_stale" in codes:
        cooldown_path = config.data_dir / "health_last_restart.json"
        last_restart = None
        if cooldown_path.exists():
            try:
                last_restart = parse_iso(json.loads(cooldown_path.read_text()).get("at"))
            except ValueError:
                last_restart = None
        if last_restart and (utc_now() - last_restart).total_seconds() < RESTART_COOLDOWN_SECONDS:
            actions.append("restart skipped (cooldown)")
        else:
            result = subprocess.run(
                ["sudo", "systemctl", "restart", "wq-factory"],
                capture_output=True,
                text=True,
                timeout=90,
            )
            cooldown_path.write_text(dumps({"at": utc_now_iso()}), encoding="utf-8")
            if result.returncode == 0:
                actions.append("restarted wq-factory")
            else:
                actions.append(f"restart failed: {result.stderr[-300:]}")
    return actions


def run_doctor(config: Config, facts: dict[str, Any], issues: list[dict[str, Any]]) -> dict[str, Any] | None:
    context = {"facts": facts, "issues": issues}
    result = AgentRunner(config).run("wq-doctor", context)
    health_dir = config.data_dir / "health"
    health_dir.mkdir(parents=True, exist_ok=True)
    if result is not None:
        (health_dir / f"doctor_{utc_now().strftime('%Y%m%dT%H%M%S')}.json").write_text(
            dumps(result), encoding="utf-8"
        )
    return result


def write_health_log(config: Config, payload: dict[str, Any]) -> None:
    health_dir = config.data_dir / "health"
    health_dir.mkdir(parents=True, exist_ok=True)
    with (health_dir / "health.log").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    report_dir = config.reports_dir / "health"
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / f"{date_local()}.md"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"## {payload['time']} · {payload['status']}\n\n")
        handle.write(f"- issues: {len(payload.get('issues') or [])}\n")
        handle.write(f"- actions: {payload.get('actions')}\n")
        if payload.get("doctor"):
            handle.write(f"- doctor: {json.dumps(payload['doctor'], ensure_ascii=False)[:1000]}\n")
        handle.write("\n")


def health_check(config: Config, *, use_agent: bool = False, fix: bool = False) -> dict[str, Any]:
    facts = collect_facts(config)
    issues = determine_issues(facts)
    actions = apply_fixes(config, facts, issues) if fix else []
    doctor = run_doctor(config, facts, issues) if use_agent else None
    critical = any(issue["severity"] == "critical" for issue in issues)
    payload = {
        "time": facts["time"],
        "status": "critical" if critical else ("degraded" if issues else "healthy"),
        "facts": facts,
        "issues": issues,
        "actions": actions,
        "doctor": doctor,
    }
    write_health_log(config, payload)
    if issues:
        alert(config, "ERROR" if critical else "WARNING", "health_check", issues)
    return payload
