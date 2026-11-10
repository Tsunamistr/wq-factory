"""Persistent SQLite job queue."""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta
from typing import Any, Iterable

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..logging import get_logger
from ..utils.json import dumps, loads
from ..utils.time import parse_iso, utc_now, utc_now_iso

logger = get_logger("jobs.queue")

JOB_SIMULATE_SINGLE = "SIMULATE_SINGLE"
JOB_SIMULATE_BATCH = "SIMULATE_BATCH"
JOB_CHECK = "CHECK"
JOB_SUBMIT = "SUBMIT"
JOB_METADATA = "METADATA"
JOB_SUPER_SYNC = "SUPER_SYNC"
JOB_SUPER_PLAN = "SUPER_PLAN"
JOB_SUPER_SIMULATE = "SUPER_SIMULATE"
JOB_SUPER_CHECK = "SUPER_CHECK"
JOB_SUPER_SUBMIT = "SUPER_SUBMIT"
JOB_SUPER_MONITOR = "SUPER_MONITOR"

JOB_TYPES = {
    JOB_SIMULATE_SINGLE,
    JOB_SIMULATE_BATCH,
    JOB_CHECK,
    JOB_SUBMIT,
    JOB_METADATA,
    JOB_SUPER_SYNC,
    JOB_SUPER_PLAN,
    JOB_SUPER_SIMULATE,
    JOB_SUPER_CHECK,
    JOB_SUPER_SUBMIT,
    JOB_SUPER_MONITOR,
}

STATUS_QUEUED = "QUEUED"
STATUS_RUNNING = "RUNNING"
STATUS_WAITING = "WAITING_PLATFORM"
STATUS_SUCCEEDED = "SUCCEEDED"
STATUS_FAILED = "FAILED"
STATUS_RETRY = "RETRY"
STATUS_DEAD = "DEAD_LETTER"
STATUS_CANCELLED = "CANCELLED"

ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_RUNNING, STATUS_WAITING, STATUS_RETRY)


def _new_job_id() -> str:
    return f"JOB-{utc_now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"


def active_simulation_slots(config: Config, *, include_super: bool = True) -> int:
    """Count concurrent child simulations currently occupying platform slots.

    Empirically the platform's ``CONCURRENT_SIMULATION_LIMIT_EXCEEDED`` counts
    child simulations, so a multi-simulation batch consumes one slot per item.
    Only jobs already submitted (RUNNING / WAITING_PLATFORM) count; QUEUED and
    RETRY jobs have not consumed a platform slot yet. SuperAlpha simulations
    share the same limit and are included by default.
    """
    types = [JOB_SIMULATE_SINGLE, JOB_SIMULATE_BATCH]
    if include_super:
        types.append(JOB_SUPER_SIMULATE)
    placeholders = ",".join("?" for _ in types)
    with connection(config) as conn:
        rows = conn.execute(
            f"SELECT job_type, payload_json FROM jobs "
            f"WHERE job_type IN ({placeholders}) "
            f"AND status IN ('RUNNING','WAITING_PLATFORM')",
            tuple(types),
        ).fetchall()
    total = 0
    for row in rows:
        if row["job_type"] == JOB_SIMULATE_BATCH:
            payload = loads(row["payload_json"], {}) or {}
            total += len(payload.get("items") or [])
        else:
            total += 1
    return total


_SIM_CLAIM_LOCK = threading.Lock()


def simulation_cooldown(config: Config) -> dict[str, Any] | None:
    """Return an active manual simulation cooldown, if any.

    ``data/SIM_COOLDOWN`` is a small JSON file::

        {"until": "2026-11-10T07:30:00+00:00", "reason": "platform 429"}

    Expired files are removed automatically. Waiting-platform jobs are still
    polled; only new/retry submissions are blocked.
    """
    path = config.data_dir / "SIM_COOLDOWN"
    try:
        payload = loads(path.read_text(encoding="utf-8"), {}) or {}
    except OSError:
        return None
    until = parse_iso(str(payload.get("until") or ""))
    if until is None or until <= utc_now():
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    return payload


def set_simulation_cooldown(config: Config, seconds: float, reason: str = "") -> None:
    """Block new/retry submissions for ``seconds`` (429 backoff or manual)."""
    path = config.data_dir / "SIM_COOLDOWN"
    until = (utc_now() + timedelta(seconds=max(1.0, float(seconds)))).isoformat(
        timespec="seconds"
    )
    payload = {"until": until, "reason": reason[:200]}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dumps(payload), encoding="utf-8")
    except OSError:
        logger.debug("Could not write simulation cooldown", exc_info=True)


def job_child_count(job: dict[str, Any]) -> int:
    """Number of platform child simulations a job will occupy.

    A single simulation is one child; a multi-simulation is one child per item.
    """
    if job.get("job_type") != JOB_SIMULATE_BATCH:
        return 1
    payload = loads(job.get("payload_json"), {}) or {}
    return max(1, len(payload.get("items") or []))


def claim_simulation_job(
    config: Config,
    queue: "JobQueue",
    job_types: Iterable[str],
    *,
    include_waiting: bool = True,
) -> dict[str, Any] | None:
    """Claim a simulation job without exceeding the shared platform limit.

    Waiting-platform jobs are already counted in the active slots, so polling
    them is always allowed. New RUNNING jobs are only claimed when the whole
    job fits: a 10-child batch must not be started with two free slots. The
    lock removes the race where several worker threads all see a free slot and
    submit at once.
    """
    types = list(job_types)
    with _SIM_CLAIM_LOCK:
        if include_waiting:
            job = queue.claim_next_waiting(types)
            if job is not None:
                return job
        if simulation_cooldown(config) is not None:
            return None
        max_slots = int(config.get("simulation.max_concurrency", 8))
        active = active_simulation_slots(config)
        if active >= max_slots:
            return None
        job = queue.claim_next(types)
        if job is None:
            return None
        needed = job_child_count(job)
        if active + needed > max_slots:
            # One legacy batch larger than the whole budget (created when
            # batch_size was 10) can still be drained when nothing else runs;
            # otherwise put it back untouched. The attempt counter must not be
            # burned by a claim that never reached the platform.
            if not (
                active == 0 and needed > max_slots and job.get("platform_location")
            ):
                queue.release(job["id"])
                return None
        return job


class JobQueue:
    def __init__(self, config: Config):
        self.config = config

    def _event(self, conn, job_id: str, event: str, detail: Any = None) -> None:
        conn.execute(
            "INSERT INTO job_events(job_id, event, detail_json, created_at) VALUES (?, ?, ?, ?)",
            (job_id, event, dumps(detail) if detail is not None else None, utc_now_iso()),
        )

    def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any],
        *,
        priority: int = 100,
        idempotency_key: str | None = None,
        max_attempts: int = 5,
    ) -> str:
        if job_type not in JOB_TYPES:
            raise ValueError(f"Unknown job_type: {job_type}")

        with transaction(self.config) as conn:
            if idempotency_key:
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing:
                    return str(existing["id"])

            job_id = _new_job_id()
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO jobs(
                    id, job_type, status, priority, idempotency_key, payload_json,
                    attempt, max_attempts, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    job_id,
                    job_type,
                    STATUS_QUEUED,
                    priority,
                    idempotency_key,
                    dumps(payload),
                    max_attempts,
                    now,
                ),
            )
            self._event(conn, job_id, "job.queued", {"job_type": job_type})
            logger.info("Enqueued %s %s", job_type, job_id)
            return job_id

    def get(self, job_id: str) -> dict[str, Any] | None:
        with connection(self.config) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return row_to_dict(row)

    def list(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with connection(self.config) as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [row_to_dict(row) for row in rows]

    def claim_next(self, job_types: Iterable[str], now: str | None = None) -> dict[str, Any] | None:
        types = list(job_types)
        if not types:
            return None
        placeholders = ",".join("?" for _ in types)
        now = now or utc_now_iso()

        with transaction(self.config) as conn:
            row = conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE job_type IN ({placeholders})
                  AND (
                    status = ?
                    OR (status = ? AND (next_poll_at IS NULL OR next_poll_at <= ?))
                  )
                ORDER BY priority ASC, created_at ASC
                LIMIT 1
                """,
                (*types, STATUS_QUEUED, STATUS_RETRY, now),
            ).fetchone()
            if row is None:
                return None

            job = row_to_dict(row)
            assert job is not None
            job_id = job["id"]
            attempt = int(job["attempt"]) + (1 if job["status"] in (STATUS_QUEUED, STATUS_RETRY) else 0)
            started_at = job.get("started_at") or now
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, attempt = ?, started_at = ?, next_poll_at = NULL
                WHERE id = ?
                """,
                (STATUS_RUNNING, attempt, started_at, job_id),
            )
            self._event(conn, job_id, "job.started", {"attempt": attempt})
            job["status"] = STATUS_RUNNING
            job["attempt"] = attempt
            job["started_at"] = started_at
            return job

    def claim_next_waiting(self, job_types: Iterable[str], now: str | None = None) -> dict[str, Any] | None:
        """Claim a WAITING_PLATFORM job whose next_poll_at is due."""
        types = list(job_types)
        if not types:
            return None
        placeholders = ",".join("?" for _ in types)
        now = now or utc_now_iso()

        with transaction(self.config) as conn:
            row = conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE job_type IN ({placeholders})
                  AND status = ?
                  AND (next_poll_at IS NULL OR next_poll_at <= ?)
                ORDER BY priority ASC, created_at ASC
                LIMIT 1
                """,
                (*types, STATUS_WAITING, now),
            ).fetchone()
            if row is None:
                return None
            job = row_to_dict(row)
            assert job is not None
            conn.execute(
                "UPDATE jobs SET status = ?, next_poll_at = NULL WHERE id = ?",
                (STATUS_RUNNING, job["id"]),
            )
            self._event(conn, job["id"], "job.resumed")
            job["status"] = STATUS_RUNNING
            job["_resumed"] = True
            return job

    def mark_waiting(
        self,
        job_id: str,
        next_poll_at: str,
        *,
        platform_location: str | None = None,
        platform_job_id: str | None = None,
        detail: Any = None,
    ) -> None:
        with transaction(self.config) as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, next_poll_at = ?,
                    platform_location = COALESCE(?, platform_location),
                    platform_job_id = COALESCE(?, platform_job_id)
                WHERE id = ?
                """,
                (STATUS_WAITING, next_poll_at, platform_location, platform_job_id, job_id),
            )
            self._event(conn, job_id, "job.waiting_platform", detail)

    def mark_succeeded(self, job_id: str, result: Any = None) -> None:
        with transaction(self.config) as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, result_json = ?, error_message = NULL,
                    finished_at = ?, next_poll_at = NULL
                WHERE id = ?
                """,
                (STATUS_SUCCEEDED, dumps(result) if result is not None else None, utc_now_iso(), job_id),
            )
            self._event(conn, job_id, "job.completed")

    def mark_failed(self, job_id: str, error: str, *, retry: bool = True, retry_delay_seconds: float = 30.0) -> str:
        with transaction(self.config) as conn:
            row = conn.execute("SELECT attempt, max_attempts FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return STATUS_FAILED
            attempt = int(row["attempt"])
            max_attempts = int(row["max_attempts"])
            if retry and attempt < max_attempts:
                next_poll = (utc_now() + timedelta(seconds=retry_delay_seconds)).isoformat(timespec="seconds")
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, error_message = ?, next_poll_at = ?, finished_at = NULL
                    WHERE id = ?
                    """,
                    (STATUS_RETRY, error[:2000], next_poll, job_id),
                )
                self._event(conn, job_id, "job.retry", {"error": error[:500], "attempt": attempt})
                return STATUS_RETRY

            final = STATUS_DEAD if retry else STATUS_FAILED
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, error_message = ?, finished_at = ?, next_poll_at = NULL
                WHERE id = ?
                """,
                (final, error[:2000], utc_now_iso(), job_id),
            )
            self._event(conn, job_id, "job.dead_letter" if retry else "job.failed", {"error": error[:500]})
            return final

    def cancel(self, job_id: str) -> None:
        with transaction(self.config) as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, finished_at = ? WHERE id = ? AND status IN (?, ?, ?)",
                (STATUS_CANCELLED, utc_now_iso(), job_id, STATUS_QUEUED, STATUS_RETRY, STATUS_WAITING),
            )
            self._event(conn, job_id, "job.cancelled")

    def release(self, job_id: str) -> None:
        """Return a claimed-but-not-submitted job to the queue.

        Used when the platform does not have enough free child slots for the
        whole job. The claim never reached the platform, so it must not consume
        an attempt.
        """
        with transaction(self.config) as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, attempt = MAX(attempt - 1, 0),
                    started_at = NULL, next_poll_at = NULL
                WHERE id = ? AND status = ?
                """,
                (STATUS_QUEUED, job_id, STATUS_RUNNING),
            )
            self._event(conn, job_id, "job.released")

    def defer(
        self,
        job_id: str,
        error: str,
        delay_seconds: float,
        *,
        keep_waiting: bool = False,
    ) -> None:
        """Retry a job after a delay without spending one of its attempts.

        Platform 429 / concurrency-limit responses are not the job's fault and
        a burst would otherwise exhaust ``max_attempts`` within a minute. A job
        that already owns a platform simulation stays in WAITING_PLATFORM so it
        keeps being polled and counted against the slot budget.
        """
        next_poll = (utc_now() + timedelta(seconds=max(0.0, delay_seconds))).isoformat(
            timespec="seconds"
        )
        status = STATUS_WAITING if keep_waiting else STATUS_RETRY
        with transaction(self.config) as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, error_message = ?, next_poll_at = ?,
                    attempt = MAX(attempt - 1, 0), finished_at = NULL
                WHERE id = ?
                """,
                (status, error[:2000], next_poll, job_id),
            )
            self._event(conn, job_id, "job.deferred", {"error": error[:500], "delay": delay_seconds})

    def set_platform_location(self, job_id: str, location: str) -> None:
        with transaction(self.config) as conn:
            conn.execute(
                """
                UPDATE jobs
                SET platform_location = ?, platform_job_id = ?, started_at = ?
                WHERE id = ?
                """,
                (
                    location,
                    location.rstrip("/").split("/")[-1],
                    utc_now_iso(),
                    job_id,
                ),
            )
            self._event(conn, job_id, "job.location_set", {"location": location})

    def clear_platform_location(self, job_id: str) -> None:
        with transaction(self.config) as conn:
            conn.execute(
                "UPDATE jobs SET platform_location = NULL, platform_job_id = NULL WHERE id = ?",
                (job_id,),
            )
            self._event(conn, job_id, "job.location_cleared")

    def split_oversized_batches(self, max_children: int) -> int:
        """Split legacy multi-simulations into chunks that fit the slot budget.

        Older versions queued batches of up to 10 children. With the platform
        counting children, such a job can never be claimed safely. Only jobs
        that have never been submitted are split; a job that already has a
        platform location is left alone so its running simulation is not lost.
        """
        max_children = max(1, int(max_children))
        with connection(self.config) as conn:
            rows = conn.execute(
                """
                SELECT id, priority, max_attempts, payload_json FROM jobs
                WHERE job_type = ? AND status IN (?, ?)
                  AND platform_location IS NULL
                """,
                (JOB_SIMULATE_BATCH, STATUS_QUEUED, STATUS_RETRY),
            ).fetchall()
        split = 0
        for row in rows:
            payload = loads(row["payload_json"], {}) or {}
            items = payload.get("items") or []
            if len(items) <= max_children:
                continue
            settings = payload.get("settings") or {}
            for index in range(0, len(items), max_children):
                chunk = items[index : index + max_children]
                self.enqueue(
                    JOB_SIMULATE_BATCH,
                    {"items": chunk, "settings": settings},
                    priority=int(row["priority"] or 100),
                    idempotency_key=f"sim-batch-split:{row['id']}:{index // max_children}",
                    max_attempts=int(row["max_attempts"] or 5),
                )
            self.cancel(row["id"])
            split += 1
            logger.info(
                "Split oversized batch %s (%s children) into chunks of %s",
                row["id"],
                len(items),
                max_children,
            )
        return split

    def recover_stale(self, stale_after_seconds: float = 300.0) -> int:
        """Reset RUNNING jobs that have not been updated for a while.

        A worker that dies mid-job leaves a RUNNING row. On startup we put it
        back into RETRY so another worker can pick it up.
        """
        cutoff = (utc_now() - timedelta(seconds=stale_after_seconds)).isoformat(timespec="seconds")
        with transaction(self.config) as conn:
            rows = conn.execute(
                "SELECT id FROM jobs WHERE status = ? AND COALESCE(started_at, created_at) < ?",
                (STATUS_RUNNING, cutoff),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE jobs SET status = ?, next_poll_at = ? WHERE id = ?",
                    (STATUS_RETRY, utc_now_iso(), row["id"]),
                )
                self._event(conn, row["id"], "job.recovered")
            if rows:
                logger.warning("Recovered %s stale running jobs", len(rows))
            return len(rows)

    def stats(self) -> dict[str, int]:
        with connection(self.config) as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
            return {row["status"]: int(row["n"]) for row in rows}

    def events(self, job_id: str) -> list[dict[str, Any]]:
        with connection(self.config) as conn:
            rows = conn.execute(
                "SELECT * FROM job_events WHERE job_id = ? ORDER BY id ASC",
                (job_id,),
            ).fetchall()
            return [row_to_dict(row) for row in rows]

    def payload(self, job: dict[str, Any]) -> dict[str, Any]:
        return loads(job.get("payload_json"), {}) or {}
