"""SuperAlpha worker: sync components, plan variants, simulate, check, submit."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..config import Config
from ..db.connection import transaction
from ..jobs.queue import (
    JOB_SUPER_CHECK,
    JOB_SUPER_MONITOR,
    JOB_SUPER_PLAN,
    JOB_SUPER_SIMULATE,
    JOB_SUPER_SUBMIT,
    JOB_SUPER_SYNC,
    JobQueue,
    active_simulation_slots,
    claim_simulation_job,
)
from ..logging import get_logger
from ..platform.client import note_simulation_slot_release
from ..policies import quota_feedback, runtime_control
from ..research.superalpha import record_superalpha, simulate_superalpha, sync_platform_alphas
from ..research.superalpha_flow import (
    daily_submission_count,
    enqueue_variants,
    evaluate_superalpha,
    expire_stale_variants,
    monitor_superalphas,
    platform_day,
    submit_superalpha,
)
from ..research.superalpha_research import generate_research_variants
from ..utils.json import dumps, loads
from ..utils.time import parse_iso, utc_now, utc_now_iso

logger = get_logger("jobs.superalpha_worker")


class SuperAlphaWorker:
    def __init__(self, config: Config):
        self.config = config
        self.queue = JobQueue(config)
        self._stop = threading.Event()
        self.concurrency = int(config.get("superalpha.max_concurrent", 3))
        self.sync_interval = float(config.get("superalpha.sync_interval_hours", 6)) * 3600
        self.monitor_interval = float(config.get("superalpha.monitor_interval_hours", 6)) * 3600

    def stop(self) -> None:
        self._stop.set()

    # --- helpers ------------------------------------------------------------

    def _last_job_at(self, job_type: str) -> str | None:
        from ..db.connection import connection

        with connection(self.config) as conn:
            row = conn.execute(
                "SELECT MAX(created_at) AS t FROM jobs WHERE job_type = ?", (job_type,)
            ).fetchone()
        return row["t"] if row else None

    def _has_active(self, job_type: str) -> bool:
        from ..db.connection import connection

        with connection(self.config) as conn:
            row = conn.execute(
                "SELECT 1 FROM jobs WHERE job_type = ? "
                "AND status IN ('QUEUED','RUNNING','WAITING_PLATFORM','RETRY') LIMIT 1",
                (job_type,),
            ).fetchone()
        return row is not None

    def _maybe_enqueue_periodic(self) -> None:
        now = utc_now()
        last_sync = parse_iso(self._last_job_at(JOB_SUPER_SYNC))
        if not self._has_active(JOB_SUPER_SYNC) and (
            last_sync is None or (now - last_sync).total_seconds() >= self.sync_interval
        ):
            self.queue.enqueue(JOB_SUPER_SYNC, {}, priority=10)
            logger.info("Enqueued SUPER_SYNC")
        last_monitor = parse_iso(self._last_job_at(JOB_SUPER_MONITOR))
        if not self._has_active(JOB_SUPER_MONITOR) and (
            last_monitor is None or (now - last_monitor).total_seconds() >= self.monitor_interval
        ):
            self.queue.enqueue(JOB_SUPER_MONITOR, {}, priority=20)
            logger.info("Enqueued SUPER_MONITOR")
        # Retry a READY candidate when the platform daily quota is available.
        daily_max = int(self.config.get("superalpha.daily_max", 1))
        if daily_submission_count(self.config) < daily_max and not self._has_active(JOB_SUPER_SUBMIT):
            last_submit = parse_iso(self._last_job_at(JOB_SUPER_SUBMIT))
            retry_seconds = float(
                self.config.get("superalpha.submit_retry_seconds", 900)
            )
            if last_submit is None or (now - last_submit).total_seconds() >= retry_seconds:
                from ..db.connection import connection

                with connection(self.config) as conn:
                    row = conn.execute(
                        "SELECT alpha_id FROM superalpha_variants "
                        "WHERE status = 'READY' AND alpha_id IS NOT NULL "
                        "ORDER BY score DESC LIMIT 1"
                    ).fetchone()
                if row and row["alpha_id"]:
                    retry_seconds = max(60, int(retry_seconds))
                    # Key by BRAIN day and retry bucket: the previous UTC-date
                    # key was created before the ET day rolled, so it deduped
                    # every attempt for the new platform day and the worker
                    # retried the already-finished job in a tight loop.
                    bucket = int(now.timestamp() // retry_seconds)
                    key = (
                        f"super-submit:{row['alpha_id']}:"
                        f"{platform_day(self.config)}:{bucket}"
                    )
                    if not self.queue.has_idempotency_key(key):
                        self.queue.enqueue(
                            JOB_SUPER_SUBMIT,
                            {"alpha_id": row["alpha_id"]},
                            priority=15,
                            idempotency_key=key,
                        )
                        logger.info("Enqueued SUPER_SUBMIT for READY %s", row["alpha_id"])
                elif bool(self.config.get("superalpha.daily_fallback", True)):
                    # No READY variant: still fill the daily SuperAlpha slot with
                    # the strongest unsubmitted simulation.
                    self._fallback_daily_submit(now)

    def _fallback_daily_submit(self, now) -> None:
        # Key the throttle by BRAIN day so the first attempt fires immediately
        # after the daily reset instead of waiting out the previous interval.
        throttle = self.config.data_dir / "last_superalpha_fallback.json"
        today = platform_day(self.config)
        try:
            state = loads(throttle.read_text(encoding="utf-8"), {}) or {}
        except OSError:
            state = {}
        interval = float(
            self.config.get("superalpha.daily_fallback_interval_seconds", 10800)
        )
        try:
            last = float(state.get("at") or 0)
        except (TypeError, ValueError):
            last = 0.0
        if state.get("day") == today and now.timestamp() - last < interval:
            return
        try:
            throttle.parent.mkdir(parents=True, exist_ok=True)
            throttle.write_text(
                dumps({"day": today, "at": now.timestamp()}), encoding="utf-8"
            )
        except OSError:
            pass
        from ..research.superalpha_flow import submit_best_unsubmitted

        result = submit_best_unsubmitted(
            self.config,
            limit=int(self.config.get("superalpha.daily_fallback_attempts", 3)),
        )
        if result.get("status") == "submitted":
            logger.info(
                "SuperAlpha daily fallback submitted %s", result.get("alpha_id")
            )

    # --- control jobs -------------------------------------------------------

    def _process_control(self, job: dict[str, Any]) -> None:
        job_type = job["job_type"]
        try:
            if job_type == JOB_SUPER_SYNC:
                count = sync_platform_alphas(self.config)
                self.queue.enqueue(JOB_SUPER_PLAN, {}, priority=30)
                self.queue.mark_succeeded(job["id"], {"synced": count})
                logger.info("SuperAlpha sync complete: %s alphas", count)
            elif job_type == JOB_SUPER_PLAN:
                expire_stale_variants(self.config)
                variants = generate_research_variants(self.config)
                limit = int(self.config.get("superalpha.max_variants_per_plan", 6))
                enqueued = enqueue_variants(self.config, variants, limit=limit)
                self.queue.mark_succeeded(
                    job["id"], {"variants": len(variants), "enqueued": enqueued}
                )
                logger.info("SuperAlpha plan: %s variants, enqueued %s", len(variants), enqueued)
            elif job_type == JOB_SUPER_CHECK:
                payload = loads(job.get("payload_json"), {}) or {}
                result = evaluate_superalpha(self.config, str(payload["alpha_id"]))
                if result.get("status") == "pending":
                    created = parse_iso(job.get("created_at"))
                    timeout = float(self.config.get("superalpha.check_timeout_seconds", 3600))
                    if created and (utc_now() - created).total_seconds() > timeout:
                        with transaction(self.config) as conn:
                            conn.execute(
                                "UPDATE superalpha_variants SET status = 'REJECTED', "
                                "reason = 'check pending timeout', updated_at = ? "
                                "WHERE alpha_id = ?",
                                (utc_now_iso(), payload.get("alpha_id")),
                            )
                        self.queue.mark_failed(
                            job["id"], "check pending timeout", retry=False
                        )
                    else:
                        next_poll = time.strftime(
                            "%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + 60)
                        )
                        self.queue.mark_waiting(job["id"], next_poll, detail=result)
                else:
                    self.queue.mark_succeeded(job["id"], result)
            elif job_type == JOB_SUPER_SUBMIT:
                payload = loads(job.get("payload_json"), {}) or {}
                result = submit_superalpha(self.config, str(payload["alpha_id"]))
                self.queue.mark_succeeded(job["id"], result)
                logger.info("SuperAlpha submit: %s", result)
            elif job_type == JOB_SUPER_MONITOR:
                updated = monitor_superalphas(self.config)
                self.queue.mark_succeeded(job["id"], {"updated": updated})
                logger.info("SuperAlpha OS monitor updated %s", updated)
        except Exception as exc:  # noqa: BLE001
            logger.exception("SuperAlpha control job %s failed", job["id"])
            self.queue.mark_failed(job["id"], str(exc), retry=True, retry_delay_seconds=60)

    # --- simulation jobs ----------------------------------------------------

    def _simulate_one(self, job: dict[str, Any]) -> None:
        payload = loads(job.get("payload_json"), {}) or {}
        variant_id = str(payload.get("variant_id") or "")
        simulation = {
            "type": "SUPER",
            "settings": payload.get("settings") or {},
            "selection": payload.get("selection") or "",
            "combo": payload.get("combo") or "",
        }
        try:
            details = simulate_superalpha(
                self.config,
                simulation,
                poll_seconds=10,
                max_wait=int(self.config.get("superalpha.simulation_timeout_seconds", 900)),
            )
            if not details:
                raise RuntimeError("simulation failed or timed out")
            alpha_id = str(details.get("id"))
            with transaction(self.config) as conn:
                conn.execute(
                    "UPDATE superalpha_variants SET alpha_id = ?, status = 'CHECK', updated_at = ? "
                    "WHERE id = ?",
                    (alpha_id, utc_now_iso(), variant_id),
                )
            record_superalpha(self.config, details)
            metrics = details.get("is") or {}
            sharpe = float(metrics.get("sharpe") or 0.0)
            fitness = float(metrics.get("fitness") or 0.0)
            pre_score = 0.6 * max(0.0, min(1.0, sharpe / 3.0)) + 0.4 * max(
                0.0, min(1.0, fitness / 2.0)
            )
            with transaction(self.config) as conn:
                conn.execute(
                    "UPDATE superalpha_variants SET score = ?, updated_at = ? WHERE id = ?",
                    (pre_score, utc_now_iso(), variant_id),
                )
            self.queue.enqueue(
                JOB_SUPER_CHECK,
                {"alpha_id": alpha_id, "variant_id": variant_id},
                priority=max(1, min(100, int(round(100 - pre_score * 95)))),
            )
            self.queue.mark_succeeded(job["id"], {"alpha_id": alpha_id})
            logger.info("SuperAlpha simulation complete: %s", alpha_id)
        except Exception as exc:  # noqa: BLE001
            logger.error("SuperAlpha simulation failed: %s", exc)
            with transaction(self.config) as conn:
                conn.execute(
                    "UPDATE superalpha_variants SET status = 'REJECTED', reason = ?, updated_at = ? "
                    "WHERE id = ?",
                    (str(exc)[:500], utc_now_iso(), variant_id),
                )
            self.queue.mark_failed(job["id"], str(exc), retry=False)
        finally:
            # The platform frees a concurrency slot asynchronously; hold the
            # next submission for the configured grace period.
            note_simulation_slot_release()

    def _check_loop(self) -> None:
        while not self._stop.is_set():
            job = self.queue.claim_next([JOB_SUPER_CHECK]) or self.queue.claim_next_waiting(
                [JOB_SUPER_CHECK]
            )
            if job is None:
                time.sleep(2)
                continue
            self._process_control(job)
            interval = float(self.config.get("superalpha.check_interval_seconds", 10))
            if interval > 0:
                time.sleep(interval)

    def _simulate_loop(self) -> None:
        while not self._stop.is_set():
            if (
                quota_feedback.hold_active(self.config)
                or runtime_control.is_hold(self.config)
                or not runtime_control.superalpha_enabled(self.config)
            ):
                time.sleep(5)
                continue
            # SuperAlpha shares the account-wide simulation ceiling with regular
            # alphas. Only take a slot while regular backtests leave headroom,
            # otherwise every SuperAlpha run steals a backtest slot and the
            # platform answers 429 CONCURRENT_SIMULATION_LIMIT_EXCEEDED.
            headroom = int(self.config.get("superalpha.regular_headroom", 3))
            if active_simulation_slots(self.config, include_super=False) >= headroom:
                time.sleep(5)
                continue
            job = claim_simulation_job(
                self.config,
                self.queue,
                [JOB_SUPER_SIMULATE],
                include_waiting=False,
                max_slots=int(
                    self.config.get("superalpha.simulation_concurrency", 3)
                ),
                count_regular=False,
                combined_max=int(
                    self.config.get("superalpha.combined_max_concurrent", 8)
                ),
            )
            if job is None:
                time.sleep(2)
                continue
            self._simulate_one(job)

    # --- lifecycle ----------------------------------------------------------

    def run_forever(self) -> None:
        logger.info("Starting SuperAlpha worker (concurrency=%s)", self.concurrency)
        self._maybe_enqueue_periodic()
        check_concurrency = int(self.config.get("superalpha.check_concurrency", 2))
        with ThreadPoolExecutor(max_workers=self.concurrency + check_concurrency) as pool:
            for _ in range(self.concurrency):
                pool.submit(self._simulate_loop)
            for _ in range(check_concurrency):
                pool.submit(self._check_loop)
            while not self._stop.is_set():
                job = self.queue.claim_next(
                    [
                        JOB_SUPER_SYNC,
                        JOB_SUPER_PLAN,
                        JOB_SUPER_SUBMIT,
                        JOB_SUPER_MONITOR,
                    ]
                ) or self.queue.claim_next_waiting([JOB_SUPER_SUBMIT])
                if job is None:
                    self._maybe_enqueue_periodic()
                    time.sleep(3)
                    continue
                self._process_control(job)
        logger.info("SuperAlpha worker stopped")
