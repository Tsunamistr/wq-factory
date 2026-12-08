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
from .db.connection import connection, row_to_dict, transaction
from .db.quota import latest_quota
from .logging import get_logger
from .notifications import alert
from .platform.client import recent_platform_429
from .policies import platform_rules, quota_feedback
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


def _candidate_new(config: Config, hours: float = 1.0) -> int:
    """Candidates created in the recent window (research supply)."""
    cutoff = (utc_now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    with connection(config) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM expression_candidates WHERE created_at >= ?",
            (cutoff,),
        ).fetchone()
    return int(row["n"] or 0) if row else 0


def _sim_completions(config: Config, hours: float = 1.0) -> int:
    """Simulation jobs that actually finished in the recent window.

    ``sim_active`` can be non-zero while every in-flight request is a zombie,
    so throughput needs its own signal.
    """
    cutoff = (utc_now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    with connection(config) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE job_type LIKE 'SIMULATE%' "
            "AND status = 'SUCCEEDED' AND finished_at >= ?",
            (cutoff,),
        ).fetchone()
    return int(row["n"] or 0) if row else 0


def _simulated_without_eval(config: Config) -> int:
    """Simulated alphas that still need a check.

    Alphas parked by the local PnL/self-correlation gate (local_checks.passed=0)
    are intentionally excluded from checks, so counting them produces a
    permanent false "check_starved" warning.
    """
    with connection(config) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n FROM alphas a
            WHERE a.status = 'SIMULATED'
              AND NOT EXISTS (SELECT 1 FROM evaluations e WHERE e.alpha_id = a.id)
              AND NOT EXISTS (
                  SELECT 1 FROM local_checks lc
                  WHERE lc.alpha_id = a.id AND lc.passed = 0
              )
            """
        ).fetchone()
    return int(row["n"] or 0)


def _local_gate_facts(config: Config) -> dict[str, int]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT passed, COUNT(*) AS n FROM local_checks GROUP BY passed"
        ).fetchall()
    result = {"passed": 0, "parked": 0}
    for row in rows:
        if int(row["passed"] or 0) == 1:
            result["passed"] = int(row["n"])
        else:
            result["parked"] = int(row["n"])
    return result


def _errors_recent(config: Config, minutes: int = 60) -> int:
    try:
        result = subprocess.run(
            [
                "journalctl",
                "-u",
                "wq-factory",
                "--since",
                f"-{int(minutes)} min",
                "-p",
                "err",
                "--no-pager",
                "-o",
                "cat",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        return sum(1 for line in result.stdout.splitlines() if line.strip())
    except Exception:  # noqa: BLE001
        return 0


def _submission_facts(config: Config, hours: int = 24) -> dict[str, Any]:
    cutoff = (utc_now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM submissions "
            "WHERE created_at >= ? GROUP BY status",
            (cutoff,),
        ).fetchall()
        reasons = conn.execute(
            "SELECT reject_reason, COUNT(*) AS n FROM submissions "
            "WHERE created_at >= ? AND status = 'REJECTED' "
            "AND reject_reason IS NOT NULL GROUP BY reject_reason "
            "ORDER BY n DESC LIMIT 5",
            (cutoff,),
        ).fetchall()
    return {
        "by_status": {str(row["status"]): int(row["n"]) for row in rows},
        "top_reject_reasons": [
            {"reason": str(row["reject_reason"])[:160], "count": int(row["n"])}
            for row in reasons
        ],
    }


def _stuck_jobs(config: Config, hours: float = 2.0) -> list[dict[str, Any]]:
    cutoff = (utc_now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT id, job_type, status, attempt, started_at, next_poll_at, platform_location "
            "FROM jobs WHERE status IN ('RUNNING','WAITING_PLATFORM','RETRY') "
            "AND started_at IS NOT NULL AND started_at <= ? "
            "ORDER BY started_at ASC LIMIT 10",
            (cutoff,),
        ).fetchall()
    return [row_to_dict(row) for row in rows]


def _sim_cooldown(config: Config) -> dict[str, Any]:
    path = config.data_dir / "SIM_COOLDOWN"
    if not path.exists():
        return {"active": False}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"active": True, "until": None, "reason": "unreadable"}
    return {"active": True, **payload}


def _user_systemd_available() -> bool:
    """True when a per-user systemd session is reachable."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode == 0
    except Exception:
        return False


def _service_active() -> bool:
    """Check the wq-factory unit, preferring the per-user unit when present.

    The project may run either as a system service (cloud VM) or as a user
    service (laptop, no root). The system unit is checked first for backwards
    compatibility, then the user unit.
    """
    for argv in (
        ["systemctl", "is-active", "wq-factory"],
        ["systemctl", "--user", "is-active", "wq-factory"],
    ):
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
            if result.stdout.strip() == "active":
                return True
        except Exception:
            continue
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


def _sim_worker_age_seconds(config: Config) -> float | None:
    """Seconds since the simulation worker last made progress.

    Returns None when the heartbeat file does not exist yet (older deployments
    or a worker that never started), so this never produces a false alarm.
    """
    path = config.data_dir / "sim_worker_heartbeat.json"
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    epoch = payload.get("epoch")
    if isinstance(epoch, (int, float)):
        return max(0.0, utc_now().timestamp() - float(epoch))
    last = parse_iso(payload.get("at"))
    if last is None:
        return None
    return (utc_now() - last).total_seconds()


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
        "sim_worker_age_seconds": _sim_worker_age_seconds(config),
        "paused": (config.data_dir / "PAUSED").exists(),
        "quota_hold": quota_feedback.hold_active(config),
        "quota_state": quota_feedback.build_state(config),
        "opencode_bin": opencode_bin,
        "opencode_exists": os.path.exists(opencode_bin),
        "jobs": jobs,
        "sim_active": sim_active,
        "check_active": check_active,
        "check_failures_recent": _recent_check_failures(config, hours=24),
        "errors_recent": _errors_recent(config, minutes=60),
        "platform_429_recent": recent_platform_429(
            3600.0, config.data_dir / "platform_429.json"
        ),
        "submissions": _submission_facts(config, hours=24),
        "stuck_jobs": _stuck_jobs(config, hours=2.0),
        "sim_cooldown": _sim_cooldown(config),
        "local_gate": _local_gate_facts(config),
        "platform_rules": platform_rules.staleness(
            config,
            max_age_days=float(config.get("platform_rules.max_age_days", 30)),
        ),
        "candidates": candidates,
        "alphas": alphas,
        "simulated_without_eval": _simulated_without_eval(config),
        "sim_completions_1h": _sim_completions(config, hours=1.0),
        "candidate_new_1h": _candidate_new(config, hours=1.0),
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
    # The scheduler can keep ticking while the simulation worker is wedged on a
    # dead socket, so a stale tick alone does not catch a stalled worker.
    sim_age = facts.get("sim_worker_age_seconds")
    if sim_age is not None and sim_age > 1200:
        issues.append(
            {
                "severity": "critical",
                "code": "sim_worker_stalled",
                "message": f"simulation worker has not progressed for {int(sim_age)}s",
            }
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
    cooldown = facts.get("sim_cooldown") or {}
    if (
        sim_active == 0
        and candidate_new > 0
        and not cooldown.get("active")
        and not facts.get("paused")
    ):
        issues.append(
            {"severity": "warning", "code": "sim_starved", "message": f"{candidate_new} NEW candidates but no active simulation jobs"}
        )
    completions = int(facts.get("sim_completions_1h") or 0)
    if (
        not facts.get("paused")
        and not cooldown.get("active")
        and completions == 0
        and last_sim_age is not None
        and last_sim_age > 3600
        and (sim_active > 0 or candidate_new > 0)
    ):
        issues.append(
            {
                "severity": "warning",
                "code": "sim_pipeline_stalled",
                "message": (
                    f"no simulation finished in the last hour "
                    f"(active={sim_active}, NEW={candidate_new}, "
                    f"last activity {int(last_sim_age)}s ago); check for stalled "
                    "platform jobs or exhausted candidate supply"
                ),
            }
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
    stuck = facts.get("stuck_jobs") or []
    if stuck:
        issues.append(
            {
                "severity": "warning",
                "code": "stuck_jobs",
                "message": f"{len(stuck)} job(s) have been pending for over 2h: "
                + ", ".join(f"{job.get('job_type')}:{job.get('id')}" for job in stuck[:3]),
            }
        )
    errors_recent = int(facts.get("errors_recent") or 0)
    if errors_recent >= 10:
        issues.append(
            {
                "severity": "warning" if errors_recent < 50 else "critical",
                "code": "errors_recent",
                "message": f"{errors_recent} ERROR lines in the last hour",
            }
        )
    if int(facts.get("platform_429_recent") or 0) >= 20:
        issues.append(
            {
                "severity": "warning",
                "code": "platform_429",
                "message": f"{facts['platform_429_recent']} platform 429s in the last hour",
            }
        )
    submissions = facts.get("submissions") or {}
    rejected = int((submissions.get("by_status") or {}).get("REJECTED", 0))
    if rejected >= 10:
        reasons = ", ".join(
            f"{item['reason']} x{item['count']}"
            for item in (submissions.get("top_reject_reasons") or [])[:2]
        )
        issues.append(
            {
                "severity": "warning",
                "code": "submissions_rejected",
                "message": f"{rejected} submission rejections in 24h"
                + (f": {reasons}" if reasons else ""),
            }
        )
    rules = facts.get("platform_rules") or {}
    if rules.get("stale"):
        issues.append(
            {
                "severity": "warning",
                "code": "platform_rules_stale",
                "message": "platform documentation may be out of date: "
                + "; ".join(rules.get("issues") or []),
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

    # Orphaned SUBMIT jobs: their Alpha is already terminal, or the job has been
    # waiting for hours. Retrying them cannot succeed and they mask real
    # problems in the stuck-job view.
    with transaction(config) as conn:
        cutoff_submit = (utc_now() - timedelta(hours=2)).isoformat(timespec="seconds")
        cursor = conn.execute(
            "UPDATE jobs SET status = 'CANCELLED', finished_at = ? "
            "WHERE job_type = 'SUBMIT' "
            "AND status IN ('QUEUED','RETRY','WAITING_PLATFORM','RUNNING') "
            "AND (created_at <= ? OR json_extract(payload_json, '$.alpha_id') IN "
            "     (SELECT id FROM alphas WHERE status = 'REJECTED'))",
            (utc_now_iso(), cutoff_submit),
        )
        if cursor.rowcount:
            actions.append(f"cancelled {cursor.rowcount} stale SUBMIT jobs")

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

    if "service_down" in codes or "scheduler_stale" in codes or "agent_run_stale" in codes or "sim_worker_stalled" in codes:
        actions.append(_restart_service(config))
    return actions


def _systemd_restart() -> subprocess.CompletedProcess[str]:
    """Restart the unit, using sudo for system units and the user bus otherwise.

    On a laptop there is no passwordless sudo, so the system-unit restart is
    attempted first and falls back to the per-user unit when it fails.
    """
    attempts: list[list[str]] = []
    if _user_systemd_available():
        attempts.append(["systemctl", "--user", "restart", "wq-factory"])
    attempts.append(["sudo", "-n", "systemctl", "restart", "wq-factory"])
    last: subprocess.CompletedProcess[str] | None = None
    for argv in attempts:
        try:
            last = subprocess.run(argv, capture_output=True, text=True, timeout=90)
        except Exception as exc:  # noqa: BLE001
            last = subprocess.CompletedProcess(argv, 1, "", str(exc))
            continue
        if last.returncode == 0:
            return last
    if last is None:
        return subprocess.CompletedProcess([], 1, "", "no restart method available")
    return last


def _restart_service(config: Config) -> str:
    """Restart wq-factory with a cooldown so the doctor cannot loop."""
    cooldown_path = config.data_dir / "health_last_restart.json"
    last_restart = None
    if cooldown_path.exists():
        try:
            last_restart = parse_iso(json.loads(cooldown_path.read_text()).get("at"))
        except ValueError:
            last_restart = None
    if last_restart and (utc_now() - last_restart).total_seconds() < RESTART_COOLDOWN_SECONDS:
        return "restart skipped (cooldown)"
    result = _systemd_restart()
    cooldown_path.write_text(dumps({"at": utc_now_iso()}), encoding="utf-8")
    if result.returncode == 0:
        return "restarted wq-factory"
    return f"restart failed: {result.stderr[-300:]}"


DOCTOR_ACTIONS = {
    "pause",
    "resume",
    "requeue_checks",
    "clear_sim_cooldown",
    "restart",
    "noop",
}


def apply_doctor_actions(
    config: Config, result: dict[str, Any] | None, facts: dict[str, Any]
) -> list[str]:
    """Execute the doctor's proposed actions from a fixed whitelist.

    Disabled by default (``health.doctor_actions_enabled``): the doctor advises,
    the deterministic kernel fixes. Even when enabled, unknown actions are
    ignored and the number of actions per run is capped.
    """
    if not result or not bool(config.get("health.doctor_actions_enabled", False)):
        return []
    applied: list[str] = []
    limit = int(config.get("health.max_actions_per_run", 3))
    for item in (result.get("actions") or [])[: max(1, limit)]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip().lower()
        if name not in DOCTOR_ACTIONS or name == "noop":
            continue
        try:
            if name == "pause":
                (config.data_dir / "PAUSED").write_text("paused by doctor\n", encoding="utf-8")
                applied.append("paused scheduler")
            elif name == "resume":
                path = config.data_dir / "PAUSED"
                if path.exists():
                    path.unlink()
                applied.append("resumed scheduler")
            elif name == "clear_sim_cooldown":
                path = config.data_dir / "SIM_COOLDOWN"
                if path.exists():
                    path.unlink()
                applied.append("cleared simulation cooldown")
            elif name == "requeue_checks":
                now = utc_now_iso()
                with transaction(config) as conn:
                    cursor = conn.execute(
                        "UPDATE jobs SET next_poll_at = ? "
                        "WHERE job_type = 'CHECK' AND status = 'WAITING_PLATFORM' "
                        "AND (next_poll_at IS NULL OR next_poll_at > ?)",
                        (now, now),
                    )
                applied.append(f"nudged {cursor.rowcount} waiting checks")
            elif name == "restart":
                applied.append(_restart_service(config))
        except Exception as exc:  # noqa: BLE001
            applied.append(f"{name} failed: {exc}")
            logger.warning("Doctor action %s failed: %s", name, exc)
        else:
            alert(
                config,
                "INFO",
                "doctor_action",
                {"action": name, "reason": str(item.get("reason") or "")[:200]},
            )
    return applied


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
    if fix and doctor:
        actions.extend(apply_doctor_actions(config, doctor, facts))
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
