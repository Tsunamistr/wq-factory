"""Persistent SQLite job queue."""

from __future__ import annotations

import json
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


def active_simulation_slots(
    config: Config,
    *,
    include_super: bool = True,
    include_regular: bool = True,
) -> int:
    """Count concurrent platform simulation REQUESTS.

    BRAIN's ``CONCURRENT_SIMULATION_LIMIT_EXCEEDED`` limit applies to requests:
    one multi-simulation request (up to 8-10 children) occupies one slot and
    runs its children in parallel. Empirically this account accepted 6
    concurrent requests and rejected the 7th, while a 10-child batch was
    accepted on its own. Only jobs already submitted (RUNNING /
    WAITING_PLATFORM) count; QUEUED and RETRY jobs have not consumed a slot
    yet.

    SuperAlpha simulations have their own concurrency pool on the platform
    (3 requests), so callers pass ``include_regular=False`` or
    ``include_super=False`` to enforce the two pools separately.
    """
    types: list[str] = []
    if include_regular:
        types.extend([JOB_SIMULATE_SINGLE, JOB_SIMULATE_BATCH])
    if include_super:
        types.append(JOB_SUPER_SIMULATE)
    if not types:
        return 0
    placeholders = ",".join("?" for _ in types)
    with connection(config) as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM jobs "
            f"WHERE job_type IN ({placeholders}) "
            f"AND status IN ('RUNNING','WAITING_PLATFORM')",
            tuple(types),
        ).fetchone()
    return int((row["n"] if row else 0) or 0)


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


def claim_simulation_job(
    config: Config,
    queue: "JobQueue",
    job_types: Iterable[str],
    *,
    include_waiting: bool = True,
    max_slots: int | None = None,
    count_super: bool = True,
    count_regular: bool = True,
    combined_max: int | None = None,
) -> dict[str, Any] | None:
    """Claim a simulation request without exceeding the platform limit.

    Waiting-platform jobs are already counted in the active slots, so polling
    them is always allowed. A new job is only claimed when fewer than
    ``max_slots`` (default ``simulation.max_concurrency``) requests are already
    in flight. One multi-simulation request counts as one slot regardless of
    its child count. The lock removes the race where several worker threads all
    see a free slot and submit at once.

    Regular and SuperAlpha simulations use separate platform pools:
    ``count_regular=False`` limits against the SuperAlpha pool only and
    ``count_super=False`` keeps SuperAlpha requests out of the regular budget.
    """
    types = list(job_types)
    with _SIM_CLAIM_LOCK:
        if include_waiting:
            job = queue.claim_next_waiting(types)
            if job is not None:
                return job
        if simulation_cooldown(config) is not None:
            return None
        if max_slots is None:
            max_slots = int(config.get("simulation.max_concurrency", 8))
        active = active_simulation_slots(
            config, include_super=count_super, include_regular=count_regular
        )
        if active >= int(max_slots):
            return None
        if combined_max is not None and active_simulation_slots(config) >= int(
            combined_max
        ):
            # Regular and SuperAlpha have separate pools, but the account still
            # has one global concurrency ceiling (CONCURRENT_SIMULATION_LIMIT_EXCEEDED
            # at 9 requests with 6 regular + 3 SuperAlpha).
            return None
        return queue.claim_next(types)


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

    def has_idempotency_key(self, key: str) -> bool:
        with connection(self.config) as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM jobs WHERE idempotency_key = ? LIMIT 1", (key,)
                ).fetchone()
                is not None
            )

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

    def reset_deadline(self, job_id: str) -> None:
        """Restart the job's elapsed-time budget without changing its status."""
        with transaction(self.config) as conn:
            conn.execute(
                "UPDATE jobs SET started_at = ? WHERE id = ?",
                (utc_now_iso(), job_id),
            )
            self._event(conn, job_id, "job.deadline_reset")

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

    def combine_small_batches(self, max_children: int) -> int:
        """Pack queued single/small batches into full multi-simulation requests.

        One multi-simulation request occupies one platform slot, so a request
        with 8 children is ~8x more productive than a request with 1. Jobs are
        grouped by settings and bin-packed; a bin is only merged when it holds
        at least two jobs, so a lone job is never cancelled and re-created on
        every scheduler tick.
        """
        max_children = max(2, int(max_children))
        with connection(self.config) as conn:
            rows = conn.execute(
                """
                SELECT id, job_type, priority, max_attempts, payload_json, created_at
                FROM jobs
                WHERE job_type IN (?, ?) AND status IN (?, ?)
                  AND platform_location IS NULL
                ORDER BY priority, created_at
                """,
                (
                    JOB_SIMULATE_SINGLE,
                    JOB_SIMULATE_BATCH,
                    STATUS_QUEUED,
                    STATUS_RETRY,
                ),
            ).fetchall()
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            payload = loads(row["payload_json"], {}) or {}
            settings = payload.get("settings") or {}
            if row["job_type"] == JOB_SIMULATE_SINGLE:
                items = [
                    {
                        "alpha_id": payload.get("alpha_id"),
                        "expression": payload.get("expression"),
                    }
                ]
            else:
                items = list(payload.get("items") or [])
            items = [item for item in items if item.get("expression") and item.get("alpha_id")]
            if not items or len(items) >= max_children:
                continue
            key = json.dumps(settings, sort_keys=True)
            groups.setdefault(key, []).append(
                {
                    "id": row["id"],
                    "priority": int(row["priority"] or 100),
                    "max_attempts": int(row["max_attempts"] or 5),
                    "items": items,
                    "settings": settings,
                }
            )

        merged = 0
        for jobs in groups.values():
            bins: list[list[dict[str, Any]]] = []
            for job in jobs:
                for bucket in bins:
                    if sum(len(j["items"]) for j in bucket) + len(job["items"]) <= max_children:
                        bucket.append(job)
                        break
                else:
                    bins.append([job])
            for bucket in bins:
                if len(bucket) < 2:
                    continue
                items = [item for job in bucket for item in job["items"]]
                first, last = bucket[0]["id"], bucket[-1]["id"]
                ids = [job["id"] for job in bucket]
                placeholders = ",".join("?" for _ in ids)
                # Claim and merge under the same lock the workers use, so a
                # job cannot move to RUNNING after we selected it and before
                # we cancel it (which would submit its items twice).
                with _SIM_CLAIM_LOCK:
                    with connection(self.config) as conn:
                        still = conn.execute(
                            f"SELECT COUNT(*) AS n FROM jobs WHERE id IN ({placeholders}) "
                            "AND status IN (?, ?)",
                            (*ids, STATUS_QUEUED, STATUS_RETRY),
                        ).fetchone()
                    if int((still["n"] if still else 0) or 0) != len(ids):
                        continue
                    self.enqueue(
                        JOB_SIMULATE_BATCH,
                        {"items": items, "settings": bucket[0]["settings"]},
                        priority=min(job["priority"] for job in bucket),
                        idempotency_key=f"sim-batch-merge:{first}:{last}",
                        max_attempts=min(job["max_attempts"] for job in bucket),
                    )
                    for job_id in ids:
                        self.cancel(job_id)
                merged += 1
        return merged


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
