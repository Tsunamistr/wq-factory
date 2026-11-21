"""Check worker: fetches platform checks, correlations, and classifies tier."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

from ..config import Config
from ..db.alphas import get_alpha, get_latest_simulation_result, set_alpha_status
from ..db.checks import save_checks, save_correlation, save_evaluation
from ..evaluation.scoring import score_alpha
from ..evaluation.tiers import classify
from ..logging import get_logger
from ..platform.checks import by_name, extract_checks, hard_failures
from ..platform.checks import summarize as summarize_checks
from ..platform.client import PlatformClient
from ..policies.direction import record_submittable
from ..research.themes import theme_multiplier_from_checks, themes_from_checks
from ..research.descriptions import build_description
from ..policies.pools import (
    POWER_POOL,
    REGULAR,
    description_template,
    exempted_checks,
    power_pool_eligibility,
    validate_power_pool_description,
)
from ..db.candidates import get_candidate_for_alpha
from ..utils.json import loads
from ..utils.time import parse_iso, utc_now, utc_now_iso
from .queue import JOB_CHECK, JobQueue

logger = get_logger("jobs.check_worker")


def _definitive_failures(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Hard failures that Power Pool cannot exempt.

    If one of these exists the alpha is Tier C regardless of correlations, so
    there is no reason to wait up to 30 minutes for correlation endpoints.
    """
    exempt = exempted_checks(POWER_POOL)
    definitive: list[dict[str, Any]] = []
    for check in hard_failures(checks):
        name = str(check.get("name"))
        if name == "LOW_SHARPE":
            # Power Pool tolerates a LOW_SHARPE failure when the Sharpe is
            # still at least 1.0, so only a lower value is definitive.
            try:
                sharpe = float(check.get("value") or 0.0)
            except (TypeError, ValueError):
                sharpe = 0.0
            if sharpe < 1.0:
                definitive.append(check)
            continue
        if name not in exempt:
            definitive.append(check)
    return definitive


def _theme_matches(checks: list[dict[str, Any]]) -> bool:
    """Pure Power Pool submissions need an active theme match."""
    check = by_name(checks, "MATCHES_THEMES")
    return str((check or {}).get("result") or "").upper() == "PASS"


class CheckWorker:
    def __init__(self, config: Config, *, concurrency: int = 2, once: bool = False):
        self.config = config
        self.queue = JobQueue(config)
        self.concurrency = concurrency
        self.once = once
        self._stop = threading.Event()
        self._local = threading.local()
        self._operator_names: set[str] | None = None
        self.pending_timeout = int(config.get("checks.pending_timeout_seconds", 1800))
        self.min_interval = float(config.get("checks.min_interval_seconds", 10))

    def client(self) -> PlatformClient:
        client = getattr(self._local, "client", None)
        if client is None:
            client = PlatformClient.from_config(self.config)
            self._local.client = client
        return client

    def _ensure_platform_description(
        self,
        client: PlatformClient,
        alpha_details: dict[str, Any],
        alpha: dict[str, Any],
        expression: str,
        operator_names: set[str],
    ) -> None:
        """Write a PP-ready description before the checks are computed.

        Editing an Alpha resets its platform checks, so this only runs while
        the correlation checks are still PENDING (the normal state at the start
        of a check job). Alphas whose checks are already computed are left
        alone; the submit worker applies a description at submission time.
        """
        if not bool(self.config.get("checks.write_descriptions", True)):
            return
        current = str(((alpha_details.get("regular") or {}).get("description") or ""))
        if not validate_power_pool_description(current):
            return
        checks = (alpha_details.get("is") or {}).get("checks") or []
        computed = [
            check
            for check in checks
            if str(check.get("name")) in {"SELF_CORRELATION", "PROD_CORRELATION"}
            and str(check.get("result") or "").upper() not in {"PENDING", ""}
        ]
        if computed:
            return
        try:
            settings = loads(alpha.get("settings_json"), {}) or {}
            candidate = get_candidate_for_alpha(self.config, alpha["id"]) or {}
            text = build_description(
                self.config,
                expression=expression,
                settings=settings,
                hypothesis=candidate.get("hypothesis"),
                evaluation=(alpha_details.get("is") or {}),
                client=client,
            )
            if validate_power_pool_description(text):
                return
            platform_id = alpha_details.get("id") or alpha.get("platform_alpha_id")
            client.patch_alpha_properties(platform_id, description=text)
            logger.info("Wrote platform description for %s", platform_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not write description for %s: %s",
                alpha.get("platform_alpha_id"),
                exc,
            )

    def _payload(self, job: dict[str, Any]) -> dict[str, Any]:
        return loads(job.get("payload_json"), {}) or {}

    def _poll_seconds(self, job: dict[str, Any], base: int = 60) -> int:
        """Back off polling for checks that stay PENDING for a long time.

        Every poll costs 2-4 platform requests from the shared 2000-per-hour
        budget. A platform correlation can stay PENDING for hours, so polling it
        every minute for 200 alphas would starve simulations.
        """
        created = parse_iso(job.get("started_at") or job.get("created_at"))
        elapsed = (utc_now() - created).total_seconds() if created else 0.0
        if elapsed < 300:
            return base
        if elapsed < 900:
            return max(base, 120)
        if elapsed < 1800:
            return max(base, 300)
        return max(base, 900)

    def _local_self_correlation(self, alpha_id: str) -> float | None:
        """Self-correlation computed locally from the Alpha's daily PnL."""
        from ..db.connection import connection

        with connection(self.config) as conn:
            row = conn.execute(
                "SELECT sc_value FROM local_checks WHERE alpha_id = ?", (alpha_id,)
            ).fetchone()
        if row is None or row["sc_value"] is None:
            return None
        try:
            return float(row["sc_value"])
        except (TypeError, ValueError):
            return None

    def operator_names(self, client: PlatformClient) -> set[str]:
        if self._operator_names is None:
            try:
                self._operator_names = {
                    str(item.get("name"))
                    for item in client.get_operators()
                    if item.get("name")
                }
            except Exception:  # noqa: BLE001
                self._operator_names = set()
        return self._operator_names

    def process(self, job: dict[str, Any]) -> None:
        try:
            self._process(job)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Check job %s failed", job["id"])
            self.queue.mark_failed(job["id"], str(exc), retry=True, retry_delay_seconds=30)

    def _process(self, job: dict[str, Any]) -> None:
        payload = self._payload(job)
        alpha_id = payload.get("alpha_id")
        if not alpha_id:
            raise ValueError("Check job missing alpha_id")
        alpha = get_alpha(self.config, alpha_id)
        if not alpha:
            raise ValueError(f"Alpha not found: {alpha_id}")
        platform_alpha_id = payload.get("platform_alpha_id") or alpha.get("platform_alpha_id")
        if not platform_alpha_id:
            raise ValueError(f"Alpha {alpha_id} has no platform_alpha_id")

        # A slow platform check (correlations can stay PENDING for hours) must
        # never kill the alpha. Reset the deadline and try again later.
        created = parse_iso(job.get("started_at") or job.get("created_at"))
        if created and (utc_now() - created).total_seconds() > self.pending_timeout:
            self.queue.reset_deadline(job["id"])
            next_poll = (utc_now() + timedelta(seconds=1800)).isoformat(
                timespec="seconds"
            )
            self.queue.mark_waiting(
                job["id"], next_poll, detail={"reason": "check timeout; retry"}
            )
            logger.warning(
                "Check job %s exceeded %.0fs without a verdict; retrying later",
                job["id"],
                self.pending_timeout,
            )
            return

        ignored_pending = {
            str(name)
            for name in (
                self.config.get("checks.ignore_pending_pre_submit") or []
            )
        }
        client = self.client()
        alpha_details = client.get_alpha_once(platform_alpha_id)
        if alpha_details is None:
            next_poll = (utc_now() + timedelta(seconds=30)).isoformat(timespec="seconds")
            self.queue.mark_waiting(job["id"], next_poll, detail={"alpha_details": False})
            logger.info("Check job %s waiting for alpha data", job["id"])
            return

        region = (alpha_details.get("settings") or {}).get("region")
        threshold = float(self.config.get("submission.correlation_threshold", 0.7))
        correlations: dict[str, Any] = {}

        is_metrics = (alpha_details.get("is") or {})
        quality = score_alpha(self.config, is_metrics)
        expression = (alpha_details.get("regular") or {}).get("code") or alpha.get("expression") or ""
        operator_names = self.operator_names(client)
        require_risk_neutralization = bool(
            self.config.get("submission.power_pool_require_risk_neutralization", False)
        )
        self._ensure_platform_description(
            client, alpha_details, alpha, expression, operator_names
        )

        # Fast path 1: a hard failure that Power Pool cannot exempt.
        # Fast path 2: the alpha is already Power Pool eligible, which exempts
        # LOW_FITNESS and both correlation checks. There is no reason to wait
        # for the platform's slow correlation queue.
        checks = extract_checks(alpha_details, None, region=region)
        definitive = _definitive_failures(checks)
        prelim_pp = False
        prelim_reasons: list[str] = []
        if not definitive:
            prelim_pp, prelim_reasons = power_pool_eligibility(
                alpha_details=alpha_details,
                is_metrics=is_metrics,
                checks=checks,
                correlations={},
                expression=expression,
                operator_names=operator_names,
                require_risk_neutralization=require_risk_neutralization,
            )
        theme_ok = _theme_matches(checks)
        # A pure Power Pool Alpha needs an active theme. If the theme is not
        # matched we must still learn whether the Alpha is [PP + Regular],
        # because that combination is exempt from the pure-PP theme quota.
        if definitive or prelim_pp:
            # A single non-blocking attempt at the platform check. For Power
            # Pool alphas the correlation checks are exempt, so a missing
            # /check response must not block classification. Waiting for the
            # direct self/prod endpoints can deadlock PP candidates even when
            # /check already returns POWER_POOL_CORRELATION=PASS.
            platform_check = client.get_alpha_check_once(platform_alpha_id)
            if platform_check is not None:
                checks = extract_checks(alpha_details, platform_check, region=region)
                definitive = _definitive_failures(checks)
                if not definitive and prelim_pp:
                    # Re-check eligibility with the fresher platform view:
                    # POWER_POOL_CORRELATION may only appear here, and it is
                    # fatal for Power Pool submission above 0.5.
                    prelim_pp, prelim_reasons = power_pool_eligibility(
                        alpha_details=alpha_details,
                        is_metrics=is_metrics,
                        checks=checks,
                        correlations={},
                        expression=expression,
                        operator_names=operator_names,
                        require_risk_neutralization=require_risk_neutralization,
                    )
                    theme_ok = _theme_matches(checks)
            save_checks(self.config, alpha_id, platform_alpha_id, region, checks)
            logger.info(
                "Check job %s skipping correlation wait (%s)",
                job["id"],
                "definitive hard failure" if definitive else "power pool eligible",
            )
        else:
            # BRAIN computes the submission-time checks (self/prod correlation,
            # data diversity, theme match) when an Alpha is submitted, not after
            # the simulation. /correlations/* answers 429 THROTTLED for this
            # account and /check stays PENDING for ~20 hours, so waiting for it
            # stalls the whole pool. Use the local PnL self-correlation that the
            # local gate already computed and classify on the simulation checks
            # that are available; the submit endpoint stays the final gate.
            local_self = self._local_self_correlation(alpha_id)
            if local_self is not None:
                summary = {"max": local_self, "min": None, "max_value": local_self}
                correlations["self"] = summary
                save_correlation(self.config, alpha_id, "self", summary, threshold)

            platform_check = client.get_alpha_check_once(platform_alpha_id)
            if platform_check is not None:
                checks = extract_checks(alpha_details, platform_check, region=region)
            save_checks(self.config, alpha_id, platform_alpha_id, region, checks)
            definitive = _definitive_failures(checks)

        if definitive:
            pp_eligible, pp_reasons = False, ["skipped: definitive hard failure"]
            pool = REGULAR
        else:
            # Always recompute with the freshest checks. The preliminary value
            # only decides whether we can skip the correlation wait; it must
            # not bypass the final Power Pool correlation and theme gates.
            pp_eligible, pp_reasons = power_pool_eligibility(
                alpha_details=alpha_details,
                is_metrics=is_metrics,
                checks=checks,
                correlations=correlations,
                expression=expression,
                operator_names=operator_names,
                require_risk_neutralization=require_risk_neutralization,
            )
            pool = POWER_POOL if pp_eligible else REGULAR
            if pp_eligible and bool(
                self.config.get("submission.power_pool_require_theme", True)
            ):
                # After the first six weeks, a pure Power Pool Alpha must match
                # an active theme. [PP + Regular] is exempt, so only apply the
                # gate when the Alpha would not pass as a Regular Alpha.
                regular_tier, _ = classify(
                    self.config,
                    checks,
                    correlations,
                    quality,
                    is_metrics,
                    exempt_checks=set(),
                    pool=REGULAR,
                    ignore_pending=ignored_pending,
                )
                if regular_tier not in {"A", "B"} and not _theme_matches(checks):
                    pp_eligible = False
                    pp_reasons.append(
                        "pure Power Pool requires an active theme "
                        "(MATCHES_THEMES != PASS)"
                    )
                    pool = REGULAR
        tier, reasons = classify(
            self.config,
            checks,
            correlations,
            quality,
            is_metrics,
            exempt_checks=exempted_checks(pool),
            pool=pool,
            ignore_pending=ignored_pending,
        )
        checks_summary = summarize_checks(checks)
        matched_themes = themes_from_checks(checks)
        theme_multiplier = theme_multiplier_from_checks(checks)

        evaluation = {
            "id": f"EV-{job['id']}",
            "alpha_id": alpha_id,
            "hard_gate": "PASS" if tier in {"A", "B"} else ("PENDING" if tier == "PENDING" else "FAIL"),
            "tier": tier,
            "pool": pool,
            "pool_reasons": pp_reasons,
            "quality_score": quality,
            "sharpe": is_metrics.get("sharpe"),
            "fitness": is_metrics.get("fitness"),
            "returns": is_metrics.get("returns"),
            "turnover": is_metrics.get("turnover"),
            "drawdown": is_metrics.get("drawdown"),
            "margin": is_metrics.get("margin"),
            "checks_summary": checks_summary,
            "correlations": {kind: {"max": value.get("max"), "min": value.get("min")} for kind, value in correlations.items()},
            "themes": matched_themes,
            "theme_multiplier": theme_multiplier,
            "reason": "; ".join(
                reasons
                + ([f"power_pool: {', '.join(pp_reasons)}"] if not pp_eligible else ["power_pool eligible"])
                + (
                    [
                        "themes: "
                        + ", ".join(
                            f"{item.get('name') or item.get('id')} x{item.get('multiplier')}"
                            for item in matched_themes
                        )
                        + f" (combined x{theme_multiplier})"
                    ]
                    if matched_themes
                    else []
                )
            ),
            "decision": "candidate" if tier in {"A", "B"} else ("wait" if tier == "PENDING" else "kill"),
        }
        save_evaluation(self.config, evaluation)
        previous_tier = alpha.get("tier")
        set_alpha_status(
            self.config,
            alpha_id,
            "EVALUATED",
            tier=tier,
            pool=pool,
            quality_score=quality,
            decision=evaluation["decision"],
            decision_reason=evaluation["reason"],
        )
        if tier in {"A", "B"} and previous_tier not in {"A", "B"}:
            record_submittable(self.config, alpha.get("direction_id"))

        if tier == "PENDING":
            # Keep the job alive: PENDING correlations are not a failure.
            created = parse_iso(job.get("started_at") or job.get("created_at"))
            elapsed = (utc_now() - created).total_seconds() if created else 0
            if elapsed > self.pending_timeout:
                self.queue.reset_deadline(job["id"])
                next_poll = (utc_now() + timedelta(seconds=1800)).isoformat(
                    timespec="seconds"
                )
                self.queue.mark_waiting(
                    job["id"],
                    next_poll,
                    detail={"reason": "checks pending; retry"},
                )
                logger.warning(
                    "Check job %s still PENDING after %.0fs; retrying later",
                    job["id"],
                    elapsed,
                )
                return
            next_poll = (
                utc_now() + timedelta(seconds=self._poll_seconds(job))
            ).isoformat(timespec="seconds")
            self.queue.mark_waiting(job["id"], next_poll, detail={"reason": evaluation["reason"]})
            logger.info("Check job %s pending: %s", job["id"], evaluation["reason"])
            return

        self.queue.mark_succeeded(job["id"], evaluation)
        logger.info("Check job %s completed: tier=%s score=%.3f", job["id"], tier, quality)

    def run_once(self, max_jobs: int | None = None) -> int:
        processed = 0
        while max_jobs is None or processed < max_jobs:
            job = self.queue.claim_next([JOB_CHECK]) or self.queue.claim_next_waiting([JOB_CHECK])
            if job is None:
                break
            self.process(job)
            processed += 1
            if self.min_interval > 0:
                time.sleep(self.min_interval)
        return processed

    def _thread_loop(self) -> None:
        while not self._stop.is_set():
            job = self.queue.claim_next([JOB_CHECK]) or self.queue.claim_next_waiting([JOB_CHECK])
            if job is None:
                time.sleep(2.0)
                continue
            self.process(job)
            if self.min_interval > 0:
                time.sleep(self.min_interval)

    def run_forever(self) -> None:
        logger.info("Starting check worker with concurrency=%s", self.concurrency)
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            for _ in range(self.concurrency):
                pool.submit(self._thread_loop)
            try:
                while not self._stop.is_set():
                    time.sleep(1.0)
            except KeyboardInterrupt:
                self.stop()
        logger.info("Check worker stopped")

    def stop(self) -> None:
        self._stop.set()
