"""Simulation worker: submits and polls BRAIN simulations."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

from ..config import Config
from ..db.alphas import mark_simulated, set_alpha_status
from ..db.candidates import mark_by_alpha, requeue_by_alpha
from ..db.quota import save_quota
from ..expressions.hash import expression_hash, simulation_idempotency_key
from ..expressions.lint import ensure_valid
from ..logging import get_logger
from ..platform.client import PlatformClient, PlatformError, recent_platform_429
from ..platform.settings import canonical_settings, python_settings
from ..policies import quota_feedback, runtime_control
from ..utils.json import loads
from ..utils.time import parse_iso, utc_now
from .queue import (
    JOB_SIMULATE_BATCH,
    JOB_SIMULATE_SINGLE,
    JobQueue,
    claim_simulation_job,
)

logger = get_logger("jobs.sim_worker")


class SimulationRejected(RuntimeError):
    """The platform accepted the request but rejected the expression.

    These are deterministic validation errors, so retrying only burns quota.
    """



def build_single_payload(expression: str, settings: dict[str, Any]) -> dict[str, Any]:
    language = str((settings or {}).get("language") or "FASTEXPR").upper()
    resolved = python_settings(settings) if language == "PYTHON" else canonical_settings(settings)
    return {
        "type": "REGULAR",
        "settings": resolved,
        "regular": expression,
    }


def build_batch_payload(expressions: list[str], settings: dict[str, Any]) -> list[dict[str, Any]]:
    return [build_single_payload(expression, settings) for expression in expressions]


def _retry_after(response) -> float:
    value = response.headers.get("Retry-After")
    if value is None:
        return 0.0
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


class SimWorker:
    def __init__(
        self,
        config: Config,
        *,
        concurrency: int | None = None,
        once: bool = False,
    ):
        self.config = config
        self.queue = JobQueue(config)
        self.concurrency = concurrency or int(config.get("simulation.worker_threads", 6))
        self.once = once
        self._stop = threading.Event()
        self._local = threading.local()
        self.poll_max_seconds = int(config.get("simulation.poll_max_seconds", 7200))
        self.python_stuck_seconds = int(
            config.get("simulation.python_stuck_seconds", 300)
        )
        self._python_stuck_since: dict[str, float] = {}

    # --- thread-local client -------------------------------------------------

    def client(self) -> PlatformClient:
        client = getattr(self._local, "client", None)
        if client is None:
            client = PlatformClient.from_config(self.config)
            self._local.client = client
        return client

    # --- payload helpers ----------------------------------------------------

    def _job_payload(self, job: dict[str, Any]) -> dict[str, Any]:
        return loads(job.get("payload_json"), {}) or {}

    def _mark_waiting_from(self, job: dict[str, Any], response) -> bool:
        retry_after = _retry_after(response)
        if retry_after <= 0:
            return False
        payload = self._job_payload(job)
        language = str(
            (payload.get("settings") or {}).get("language") or "FASTEXPR"
        ).upper()
        if language == "PYTHON":
            try:
                progress = float((response.json() or {}).get("progress") or 0)
            except (TypeError, ValueError):
                progress = 0.0
            if abs(progress - 0.35) < 1e-6:
                first = self._python_stuck_since.setdefault(job["id"], time.time())
                if time.time() - first >= self.python_stuck_seconds:
                    location = job.get("platform_location")
                    if location:
                        self.client().cancel_simulation(location)
                    self._python_stuck_since.pop(job["id"], None)
                    raise SimulationRejected(
                        "Python simulation timed out at progress=0.35 after "
                        f"{self.python_stuck_seconds}s; canceled. "
                        "Simplify the code/lookback, check field types, and try a "
                        "non-risk neutralization (NONE/INDUSTRY/SECTOR/SUBINDUSTRY) "
                        "on USA first."
                    )
            else:
                self._python_stuck_since.pop(job["id"], None)
        min_poll = float(self.config.get("simulation.min_poll_seconds", 10))
        retry_after = max(retry_after, min_poll)
        next_poll = (utc_now() + timedelta(seconds=retry_after)).isoformat(timespec="seconds")
        self.queue.mark_waiting(
            job["id"],
            next_poll,
            platform_location=job.get("platform_location"),
            detail={"retry_after": retry_after},
        )
        logger.info("Job %s waiting %.1fs for platform", job["id"], retry_after)
        return True

    def _timed_out(self, job: dict[str, Any]) -> bool:
        created = parse_iso(job.get("created_at"))
        if created is None:
            return False
        return (utc_now() - created).total_seconds() > self.poll_max_seconds

    # --- main dispatch ------------------------------------------------------

    def process(self, job: dict[str, Any]) -> None:
        try:
            if job.get("_resumed") and job.get("platform_location"):
                self._resume(job)
            else:
                self._start(job)
        except PlatformError as exc:
            self._handle_failure(job, exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Unexpected error processing job %s", job["id"])
            self._handle_failure(job, exc)

    def _payload_alpha_ids(self, job: dict[str, Any]) -> list[str]:
        payload = self._job_payload(job)
        ids: list[str] = []
        if payload.get("alpha_id"):
            ids.append(str(payload["alpha_id"]))
        for item in payload.get("items") or []:
            if item.get("alpha_id"):
                ids.append(str(item["alpha_id"]))
        return list(dict.fromkeys(ids))

    def _handle_failure(self, job: dict[str, Any], exc: Exception) -> None:
        logger.error("Job %s failed: %s", job["id"], exc)
        if isinstance(exc, SimulationRejected):
            self._reject_job(job, str(exc))
            return
        text = str(exc).upper()
        rate_limited = (
            "429" in text
            or "CONCURRENT_SIMULATION_LIMIT_EXCEEDED" in text
            or "RATE_LIMIT" in text
        )
        if rate_limited:
            # Do not explode one failed batch into N single jobs while the
            # platform is already at its concurrent-simulation limit. Retry the
            # job after a longer cooldown instead.
            status = self.queue.mark_failed(
                job["id"],
                str(exc),
                retry=True,
                retry_delay_seconds=int(
                    self.config.get("simulation.rate_limit_retry_seconds", 180)
                ),
            )
            if status == "DEAD_LETTER":
                alpha_ids = self._payload_alpha_ids(job)
                outcome = requeue_by_alpha(
                    self.config,
                    alpha_ids,
                    reason="platform rate limit / concurrent simulation limit",
                    max_retries=int(
                        self.config.get("research.simulation_requeue_max", 2)
                    ),
                    priority_penalty=int(
                        self.config.get(
                            "research.simulation_requeue_priority_penalty", 20
                        )
                    ),
                )
                for alpha_id in alpha_ids:
                    set_alpha_status(
                        self.config,
                        alpha_id,
                        "REJECTED",
                        decision="requeue",
                        decision_reason="transient simulation failure; expression requeued",
                    )
                logger.info(
                    "Job %s exhausted retries; candidate requeue=%s dead=%s",
                    job["id"],
                    outcome.get("requeued"),
                    outcome.get("dead"),
                )
            logger.warning(
                "Job %s rate-limited; retrying later instead of fallback",
                job["id"],
            )
            return
        if job["job_type"] == JOB_SIMULATE_BATCH and self.config.get(
            "simulation.fallback_to_single", True
        ):
            self._fallback_batch(job, str(exc))
        else:
            self.queue.mark_failed(job["id"], str(exc), retry=True)

    def _reject_job(self, job: dict[str, Any], error: str) -> None:
        payload = self._job_payload(job)
        alpha_ids = [payload.get("alpha_id")] if payload.get("alpha_id") else []
        alpha_ids.extend(item.get("alpha_id") for item in (payload.get("items") or []))
        for alpha_id in [item for item in alpha_ids if item]:
            set_alpha_status(
                self.config,
                alpha_id,
                "REJECTED",
                decision="kill",
                decision_reason="platform rejected expression",
            )
            mark_by_alpha(self.config, alpha_id, "REJECTED")
        self.queue.mark_failed(job["id"], error, retry=False)
        logger.warning("Job %s rejected by platform; not retrying", job["id"])

    def _start(self, job: dict[str, Any]) -> None:
        payload = self._job_payload(job)
        if job["job_type"] == JOB_SIMULATE_SINGLE:
            expression = payload.get("expression") or ""
            language = str(
                (payload.get("settings") or {}).get("language") or "FASTEXPR"
            ).upper()
            if language != "PYTHON":
                ensure_valid(expression)
            payload_data = build_single_payload(expression, payload.get("settings", {}))
            location = self.client().create_simulation(payload_data)
            save_quota(self.config, self.client().last_quota, source="single")
            self._set_location(job, location)
            self._poll_and_finalize(job, location)
        elif job["job_type"] == JOB_SIMULATE_BATCH:
            items = payload.get("items") or []
            if not items:
                raise ValueError("Batch job has no items")
            language = str(
                (payload.get("settings") or {}).get("language") or "FASTEXPR"
            ).upper()
            if language == "PYTHON":
                raise ValueError("Python alphas do not support multi-simulation")
            expressions = [item["expression"] for item in items]
            for expression in expressions:
                ensure_valid(expression)
            payload_data = build_batch_payload(expressions, payload.get("settings", {}))
            location = self.client().create_simulation(payload_data)
            save_quota(self.config, self.client().last_quota, source="batch")
            self._set_location(job, location)
            self._poll_and_finalize(job, location)
        else:
            raise ValueError(f"Unsupported job type: {job['job_type']}")

    def _set_location(self, job: dict[str, Any], location: str) -> None:
        job["platform_location"] = location
        job["platform_job_id"] = location.rstrip("/").split("/")[-1]

    def _resume(self, job: dict[str, Any]) -> None:
        if self._timed_out(job):
            raise TimeoutError(f"Simulation job {job['id']} exceeded poll timeout")
        self._poll_and_finalize(job, job["platform_location"])

    def _poll_and_finalize(self, job: dict[str, Any], location: str) -> None:
        response = self.client().get_simulation(location)
        if self._mark_waiting_from(job, response):
            return

        data = response.json()
        if job["job_type"] == JOB_SIMULATE_SINGLE:
            self._finalize_single(job, data)
        else:
            self._finalize_batch(job, data)

    # --- single -------------------------------------------------------------

    def _finalize_single(self, job: dict[str, Any], data: dict[str, Any]) -> None:
        alpha_id = data.get("alpha")
        if not alpha_id:
            status = str(data.get("status") or "").upper()
            if status in {"ERROR", "FAIL"} or data.get("message"):
                raise SimulationRejected(f"Simulation rejected: {data}")
            raise ValueError(f"Simulation returned no alpha: {data}")
        details = self.client().get_alpha(alpha_id)
        payload = self._job_payload(job)
        local_alpha_id = payload.get("alpha_id")
        if local_alpha_id:
            mark_simulated(self.config, local_alpha_id, alpha_id, details, job_id=job["id"])
            mark_by_alpha(self.config, local_alpha_id, "SIMULATED")
        self.queue.mark_succeeded(
            job["id"],
            {"platform_alpha_id": alpha_id, "alpha": details},
        )
        logger.info("Simulation job %s completed: %s", job["id"], alpha_id)

    # --- batch --------------------------------------------------------------

    def _child_locations(self, children: list[Any]) -> list[str]:
        base = self.client().base_url
        locations: list[str] = []
        for child in children:
            value = str(child)
            if value.startswith("http://") or value.startswith("https://"):
                locations.append(value)
            else:
                locations.append(f"{base}/simulations/{value}")
        return locations

    def _finalize_batch(self, job: dict[str, Any], data: dict[str, Any]) -> None:
        children = data.get("children") or []
        if not children:
            raise ValueError(f"Batch simulation returned no children: {data}")

        details_list: list[tuple[str, dict[str, Any]]] = []
        for location in self._child_locations(children):
            child_response = self.client().get_simulation(location)
            if self._mark_waiting_from(job, child_response):
                return
            child_data = child_response.json()
            alpha_id = child_data.get("alpha")
            if not alpha_id:
                raise ValueError(f"Child simulation returned no alpha: {child_data}")
            details_list.append((alpha_id, self.client().get_alpha(alpha_id)))

        payload = self._job_payload(job)
        items = payload.get("items") or []
        by_expression = {
            item["expression"]: item["alpha_id"]
            for item in items
            if item.get("expression") and item.get("alpha_id")
        }
        results = []
        used: set[str] = set()
        for index, (platform_alpha_id, details) in enumerate(details_list):
            code = (details.get("regular") or {}).get("code")
            local_id = by_expression.get(code)
            if not local_id and index < len(items):
                local_id = items[index].get("alpha_id")
            if local_id and local_id not in used:
                mark_simulated(self.config, local_id, platform_alpha_id, details, job_id=job["id"])
                mark_by_alpha(self.config, local_id, "SIMULATED")
                used.add(local_id)
            results.append({"platform_alpha_id": platform_alpha_id, "alpha": details})

        self.queue.mark_succeeded(job["id"], {"results": results})
        logger.info("Batch job %s completed with %s alphas", job["id"], len(results))

    def _fallback_batch(self, job: dict[str, Any], error: str) -> None:
        payload = self._job_payload(job)
        items = payload.get("items") or []
        settings = payload.get("settings", {})
        created_jobs = []
        for item in items:
            expression = item.get("expression")
            alpha_id = item.get("alpha_id")
            if not expression or not alpha_id:
                continue
            key = "sim:" + expression_hash(expression, settings)
            fallback_job_id = self.queue.enqueue(
                JOB_SIMULATE_SINGLE,
                {"alpha_id": alpha_id, "expression": expression, "settings": settings},
                idempotency_key=key,
            )
            set_alpha_status(self.config, alpha_id, "QUEUED")
            created_jobs.append(fallback_job_id)
        self.queue.mark_failed(
            job["id"],
            f"Batch failed, fallback to single jobs {created_jobs}: {error}",
            retry=False,
        )
        logger.warning("Batch %s fell back to %s single jobs", job["id"], len(created_jobs))

    # --- loops --------------------------------------------------------------

    def run_once(self, max_jobs: int | None = None) -> int:
        processed = 0
        while max_jobs is None or processed < max_jobs:
            if quota_feedback.hold_active(self.config) or runtime_control.is_hold(
                self.config
            ):
                break
            job = claim_simulation_job(
                self.config,
                self.queue,
                [JOB_SIMULATE_SINGLE, JOB_SIMULATE_BATCH],
            )
            if job is None:
                break
            self.process(job)
            processed += 1
        return processed

    def _thread_loop(self) -> None:
        while not self._stop.is_set():
            if quota_feedback.hold_active(self.config) or runtime_control.is_hold(
                self.config
            ):
                time.sleep(5.0)
                continue
            recent_429 = recent_platform_429(
                60.0, self.config.data_dir / "platform_429.json"
            )
            if recent_429 >= int(
                self.config.get("simulation.platform_429_threshold", 10)
            ):
                cooldown = int(
                    self.config.get("simulation.platform_429_cooldown_seconds", 60)
                )
                logger.warning(
                    "Platform 429 burst (%s in 60s); cooling down %ss",
                    recent_429,
                    cooldown,
                )
                time.sleep(max(5, cooldown))
                continue
            job = claim_simulation_job(
                self.config,
                self.queue,
                [JOB_SIMULATE_SINGLE, JOB_SIMULATE_BATCH],
            )
            if job is None:
                time.sleep(2.0)
                continue
            self.process(job)

    def run_forever(self) -> None:
        import signal

        def _handle_signal(signum, frame):  # noqa: ARG001
            logger.info("Received signal %s; stopping worker", signum)
            self.stop()

        try:
            signal.signal(signal.SIGTERM, _handle_signal)
            signal.signal(signal.SIGINT, _handle_signal)
        except ValueError:
            # Not running in the main thread (e.g. tests); ignore.
            pass

        self.queue.recover_stale(stale_after_seconds=3600.0)
        logger.info("Starting sim worker with concurrency=%s", self.concurrency)
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            for _ in range(self.concurrency):
                pool.submit(self._thread_loop)
            try:
                while not self._stop.is_set():
                    time.sleep(1.0)
            except KeyboardInterrupt:
                self.stop()
        logger.info("Sim worker stopped")

    def stop(self) -> None:
        self._stop.set()
