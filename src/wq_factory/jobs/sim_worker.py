"""Simulation worker: submits and polls BRAIN simulations."""

from __future__ import annotations

import json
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
from ..platform.client import (
    PlatformClient,
    PlatformError,
    note_simulation_slot_release,
    recent_platform_429,
)
from ..platform.settings import canonical_settings, python_settings
from ..policies import quota_feedback, runtime_control
from ..utils.json import loads
from ..utils.time import parse_iso, utc_now, utc_now_iso
from .queue import (
    JOB_SIMULATE_BATCH,
    JOB_SIMULATE_SINGLE,
    JobQueue,
    claim_simulation_job,
    set_simulation_cooldown,
)

logger = get_logger("jobs.sim_worker")


class _WorkerHeartbeat:
    """Records that a simulation thread made progress.

    The simulation loop can block inside a platform request when a proxy drops
    a keep-alive socket. That leaves no log output and no queue progress while
    the service still reports "active". The heartbeat lets the health check
    notice the stall instead of requiring a manual diagnosis.
    """

    def __init__(self, config):
        self.path = config.data_dir / "sim_worker_heartbeat.json"
        self._last = 0.0
        self.beat()

    def beat(self) -> None:
        now = time.time()
        # Writing once a minute is enough for stall detection and keeps the
        # hot loop cheap.
        if now - self._last < 60.0:
            return
        self._last = now
        try:
            self.path.write_text(
                json.dumps({"at": utc_now_iso(), "epoch": now}), encoding="utf-8"
            )
        except OSError:
            pass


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
        max_slots = int(config.get("simulation.max_concurrency", 8))
        if self.concurrency < max_slots:
            logger.warning(
                "simulation.worker_threads=%s < max_concurrency=%s: only %s platform "
                "slots can ever be used",
                self.concurrency,
                max_slots,
                self.concurrency,
            )
        self.once = once
        self._stop = threading.Event()
        self._local = threading.local()
        self.poll_max_seconds = int(config.get("simulation.poll_max_seconds", 7200))
        # A simulation whose progress does not move for this long is a platform
        # zombie: it keeps its concurrency slot forever and starves the queue.
        self.stall_seconds = int(config.get("simulation.stall_seconds", 2700))
        self._progress: dict[str, tuple[float, float]] = {}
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
        if self._stalled(job, response):
            return True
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
        # started_at is refreshed when the simulation is submitted, so the cap
        # measures the age of this platform simulation, not of the queue row.
        created = parse_iso(job.get("started_at") or job.get("created_at"))
        if created is None:
            return False
        return (utc_now() - created).total_seconds() > self.poll_max_seconds

    # --- main dispatch ------------------------------------------------------

    def process(self, job: dict[str, Any]) -> None:
        try:
            location = job.get("platform_location")
            if location:
                # A retry of a job that already reached the platform must keep
                # polling the existing simulation. Re-submitting creates a
                # duplicate that holds slots for hours and is never recorded.
                if self._timed_out(job):
                    self._cancel_platform_job(job)
                    raise TimeoutError(
                        f"Simulation job {job['id']} exceeded poll timeout "
                        f"({self.poll_max_seconds}s); canceled platform simulation"
                    )
                self._poll_and_finalize(job, location)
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
        self._progress.pop(job["id"], None)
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
        if (
            "UNKNOWN VARIABLE" in text
            or "UNKNOWN FIELD" in text
            or "DOES NOT SUPPORT EVENT" in text
            or "EVENT INPUTS" in text
        ):
            # The expression references a field that does not exist in this
            # region. Resubmitting can never succeed and a batch fallback would
            # waste one slot per child.
            self._reject_job(job, str(exc))
            self.queue.mark_failed(job["id"], str(exc), retry=False)
            logger.warning(
                "Job %s rejected: invalid field/operator input in expression", job["id"]
            )
            return
        if (
            "ALL CHILD SIMULATIONS FAILED" in text
            and "ERROR WHILE RUNNING THE SIMULATION" in text
        ):
            # The platform's backend failed the whole batch; retry the batch
            # (not eight singles) after a delay.
            self.queue.clear_platform_location(job["id"])
            self.queue.mark_failed(
                job["id"],
                str(exc),
                retry=True,
                retry_delay_seconds=int(
                    self.config.get("simulation.rate_limit_retry_seconds", 600)
                ),
            )
            logger.warning(
                "Job %s: platform backend failed the batch; retrying later", job["id"]
            )
            return
        if rate_limited:
            # A 429 is a platform-capacity signal, not a bad expression. Block
            # new submissions for a while and defer the job without spending
            # one of its attempts.
            cooldown = int(
                self.config.get("simulation.platform_429_cooldown_seconds", 300)
            )
            set_simulation_cooldown(
                self.config, cooldown, reason="platform 429 / concurrent limit"
            )
            delay = int(self.config.get("simulation.rate_limit_retry_seconds", 600))
            self.queue.defer(
                job["id"],
                str(exc),
                delay,
                keep_waiting=bool(job.get("platform_location")),
            )
            logger.warning(
                "Job %s rate limited; deferred %ss, platform cooldown %ss",
                job["id"],
                delay,
                cooldown,
            )
            return
        transient = (
            "TIMEOUT" in text
            or "TIMED OUT" in text
            or "CONNECTION" in text
            or "HTTP 5" in text
        )
        if transient:
            if "TIMEOUT" in text or "TIMED OUT" in text:
                # The platform simulation (if any) was already canceled, so a
                # retry submits a fresh one instead of leaking a slot.
                status = self.queue.mark_failed(
                    job["id"],
                    str(exc),
                    retry=True,
                    retry_delay_seconds=int(
                        self.config.get("simulation.rate_limit_retry_seconds", 600)
                    ),
                )
                if status == "DEAD_LETTER":
                    self._requeue_exhausted(job, str(exc))
                logger.warning(
                    "Job %s timed out; will retry with a new simulation", job["id"]
                )
            else:
                self.queue.defer(
                    job["id"],
                    str(exc),
                    int(self.config.get("simulation.transient_retry_seconds", 120)),
                    keep_waiting=bool(job.get("platform_location")),
                )
                logger.warning("Job %s transient failure; deferred", job["id"])
            return
        # Deterministic failure: never retry the same platform simulation.
        self._cancel_platform_job(job)
        if job["job_type"] == JOB_SIMULATE_BATCH and self.config.get(
            "simulation.fallback_to_single", True
        ):
            self._fallback_batch(job, str(exc))
        else:
            self.queue.mark_failed(
                job["id"],
                str(exc),
                retry=True,
                retry_delay_seconds=int(
                    self.config.get("simulation.rate_limit_retry_seconds", 600)
                ),
            )

    def _cancel_platform_job(self, job: dict[str, Any]) -> None:
        """Best-effort cancel plus detach so a retry does not leak a slot."""
        location = job.get("platform_location")
        if not location:
            return
        canceled = self.client().cancel_simulation(location)
        if not canceled:
            logger.warning("Cancel failed for %s; detaching anyway", location)
        self.queue.clear_platform_location(job["id"])
        job["platform_location"] = None
        job["platform_job_id"] = None

    def _requeue_exhausted(self, job: dict[str, Any], reason: str) -> None:
        alpha_ids = self._payload_alpha_ids(job)
        outcome = requeue_by_alpha(
            self.config,
            alpha_ids,
            reason=reason,
            max_retries=int(self.config.get("research.simulation_requeue_max", 2)),
            priority_penalty=int(
                self.config.get("research.simulation_requeue_priority_penalty", 20)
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

    def _reject_job(self, job: dict[str, Any], error: str) -> None:
        self._progress.pop(job["id"], None)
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
        self.queue.clear_platform_location(job["id"])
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
        self.queue.set_platform_location(job["id"], location)

    def _stalled(self, job: dict[str, Any], response) -> bool:
        """Detect a simulation whose reported progress never advances.

        The platform occasionally accepts a multi-simulation but never starts
        its children (the parent stays at ``{"progress": 0.1}`` with no
        ``children``). Such a request holds a concurrency slot indefinitely.
        Cancel it after ``simulation.stall_seconds`` and either split the batch
        into single simulations or requeue the single one.
        """
        progress: float | None = None
        try:
            data = response.json() or {}
        except Exception:  # noqa: BLE001
            data = {}
        if isinstance(data, dict):
            raw = data.get("progress")
            try:
                progress = float(raw) if raw is not None else None
            except (TypeError, ValueError):
                progress = None
        now = time.time()
        previous = self._progress.get(job["id"])
        if progress is None:
            self._progress.pop(job["id"], None)
            return False
        if previous is None or previous[0] != progress:
            self._progress[job["id"]] = (progress, now)
            return False
        if now - previous[1] < self.stall_seconds:
            return False

        self._progress.pop(job["id"], None)
        location = job.get("platform_location")
        if location:
            self.client().cancel_simulation(location)
        self.queue.clear_platform_location(job["id"])
        job["platform_location"] = None
        job["platform_job_id"] = None
        reason = (
            f"platform simulation stalled at progress={progress} for "
            f"{self.stall_seconds}s"
        )
        logger.warning("Job %s stalled; canceled: %s", job["id"], reason)
        if job["job_type"] == JOB_SIMULATE_BATCH:
            # Splitting a stalled batch into eight singles multiplies the slot
            # usage by eight and usually stalls them too. Put the expressions
            # back in the NEW pool with a priority penalty instead.
            self._requeue_exhausted(job, reason)
            self.queue.mark_failed(job["id"], reason, retry=False)
        else:
            self.queue.mark_failed(
                job["id"],
                reason,
                retry=True,
                retry_delay_seconds=int(
                    self.config.get("simulation.rate_limit_retry_seconds", 600)
                ),
            )
        return True

    def _poll_and_finalize(self, job: dict[str, Any], location: str) -> None:
        response = self.client().get_simulation(location)
        if self._mark_waiting_from(job, response):
            return

        # The platform has finished this simulation, so its slot is about to be
        # reused. Hold new submissions for a grace period before refilling.
        note_simulation_slot_release()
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
        self._progress.pop(job["id"], None)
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
        failed_children: list[tuple[int, dict[str, Any]]] = []
        for index, location in enumerate(self._child_locations(children)):
            child_response = self.client().get_simulation(location)
            if self._mark_waiting_from(job, child_response):
                return
            child_data = child_response.json()
            alpha_id = child_data.get("alpha")
            if not alpha_id:
                # One bad child must not throw away the seven good results.
                failed_children.append((index, child_data))
                continue
            details_list.append((alpha_id, self.client().get_alpha(alpha_id)))
        if not details_list:
            raise ValueError(
                f"All child simulations failed: "
                f"{[data for _, data in failed_children[:2]]}"
            )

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

        for index, child_data in failed_children:
            item = items[index] if index < len(items) else None
            local_id = (item or {}).get("alpha_id")
            message = str(child_data.get("message") or child_data.get("status") or "failed")
            if local_id:
                set_alpha_status(
                    self.config,
                    local_id,
                    "REJECTED",
                    decision="kill",
                    decision_reason=f"platform child failed: {message}"[:400],
                )
                mark_by_alpha(self.config, local_id, "REJECTED")
            results.append({"alpha_id": local_id, "error": message[:300]})

        self._progress.pop(job["id"], None)
        self.queue.mark_succeeded(
            job["id"], {"results": results, "failed": len(failed_children)}
        )
        logger.info(
            "Batch job %s completed with %s alphas (%s children failed)",
            job["id"],
            len(details_list),
            len(failed_children),
        )

    def _fallback_batch(self, job: dict[str, Any], error: str) -> None:
        self._progress.pop(job["id"], None)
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
                count_super=False,
                combined_max=int(
                    self.config.get("superalpha.combined_max_concurrent", 8)
                ),
            )
            if job is None:
                break
            self.process(job)
            processed += 1
        return processed

    def _thread_loop(self) -> None:
        heartbeat = _WorkerHeartbeat(self.config)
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
                count_super=False,
                combined_max=int(
                    self.config.get("superalpha.combined_max_concurrent", 8)
                ),
            )
            if job is None:
                heartbeat.beat()
                time.sleep(2.0)
                continue
            self.process(job)
            heartbeat.beat()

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
