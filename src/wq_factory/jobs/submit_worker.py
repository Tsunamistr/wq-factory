"""Submit worker: serial, guarded submission."""

from __future__ import annotations

import re
import threading
import time
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..config import Config
from ..db.alphas import get_alpha, get_latest_simulation_result, set_alpha_status
from ..db.checks import get_checks, get_latest_evaluation
from ..db.connection import connection
from ..db.submissions import create_submission, has_submitted, update_submission
from ..evaluation.precheck import (
    POWER_POOL_EXEMPT_CHECKS,
    THEME_MATCH_CHECKS,
    blocking_checks,
    blocking_reason,
)
from ..logging import get_logger
from ..policies.direction import record_submitted
from ..db.candidates import get_candidate_for_alpha
from ..policies.pools import (
    POWER_POOL,
    REGULAR,
    description_template,
    expression_fields,
    power_pool_correlation_ok,
    validate_power_pool_description,
)
from ..platform.client import PlatformClient, PlatformError
from ..research.themes import matched_themes
from ..utils.json import loads
from ..utils.time import utc_now, utc_now_iso
from .queue import JOB_SUBMIT, JobQueue

logger = get_logger("jobs.submit_worker")


def _failed_check_names(body: str) -> list[str]:
    """Names of the checks that blocked a submission (403 body)."""
    import json

    try:
        payload = json.loads(body or "{}")
    except ValueError:
        return []
    checks = (payload.get("is") or {}).get("checks") or payload.get("checks") or []
    return [
        str(check.get("name"))
        for check in checks
        if str(check.get("result") or "").upper() in {"FAIL", "ERROR"}
    ]


def _clean_detail(value: str) -> str:
    text = (value or "").replace("?", "-").replace("\u2026", "...")
    return re.sub(r"\s+", " ", text).strip()


class SubmitWorker:
    def __init__(self, config: Config, *, once: bool = False):
        self.config = config
        self.queue = JobQueue(config)
        self.once = once
        self._stop = threading.Event()
        self._client: PlatformClient | None = None
        self._operator_names: set[str] | None = None
        self._operator_defs: dict[str, str] | None = None

    def client(self) -> PlatformClient:
        if self._client is None:
            self._client = PlatformClient.from_config(self.config)
        return self._client

    def _payload(self, job: dict[str, Any]) -> dict[str, Any]:
        return loads(job.get("payload_json"), {}) or {}

    def operator_names(self) -> set[str]:
        if self._operator_names is None:
            try:
                self._operator_names = {
                    str(item.get("name"))
                    for item in self.client().get_operators()
                    if item.get("name")
                }
            except Exception:  # noqa: BLE001
                self._operator_names = set()
        return self._operator_names

    def operator_definitions(self) -> dict[str, str]:
        if self._operator_defs is None:
            try:
                self._operator_defs = {
                    str(item.get("name")): _clean_detail(
                        str(item.get("description") or item.get("definition") or "")
                    )
                    for item in self.client().get_operators()
                    if item.get("name")
                }
            except Exception:  # noqa: BLE001
                self._operator_defs = {}
        return self._operator_defs

    def field_descriptions(self, fields: list[str], settings: dict[str, Any]) -> dict[str, str]:
        region = str(settings.get("region") or "USA")
        delay = int(settings.get("delay") or 1)
        universe = str(settings.get("universe") or "TOP3000")
        result: dict[str, str] = {}
        for field in fields:
            try:
                payload = self.client().get_datafields(
                    region=region,
                    delay=delay,
                    universe=universe,
                    search=field,
                    limit=10,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Field description lookup failed for %s: %s", field, exc)
                continue
            for item in payload.get("results") or []:
                if str(item.get("id")) == field:
                    result[field] = str(item.get("description") or "").strip()
                    break
        return result

    def _await_submit_result(self, response, timeout: float = 180.0):
        """Follow the async /submit Location until the platform answers.

        BRAIN answers POST /alphas/{id}/submit with 201 + Retry-After and a
        Location pointing back at the submit endpoint. Polling the alpha status
        straight away always sees UNSUBMITTED; the real verdict (200, or a 403
        with the failing checks) only arrives on that Location.
        """
        location = response.headers.get("Location")
        deadline = time.time() + timeout
        client = self.client()
        while location and time.time() < deadline:
            try:
                retry_after = float(response.headers.get("Retry-After") or 2)
            except (TypeError, ValueError):
                retry_after = 2.0
            time.sleep(min(max(retry_after, 1.0), 15.0))
            try:
                response = client.request_once("GET", location, timeout=60)
            except Exception:  # noqa: BLE001
                continue
            if response.status_code >= 400:
                return response
            if not response.headers.get("Retry-After"):
                return response
        return response

    def _fetch_checks(
        self, platform_alpha_id: str, attempts: int = 6
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Return (ready, checks) for the platform check payload."""
        client = self.client()
        for attempt in range(max(1, attempts)):
            try:
                response = client.request_once(
                    "GET", client._url(f"/alphas/{platform_alpha_id}/check")
                )
            except Exception:  # noqa: BLE001
                response = None
            if response is not None and response.status_code == 200 and response.text.strip():
                try:
                    payload = response.json()
                except ValueError:
                    payload = {}
                checks = (payload.get("is") or {}).get("checks") or []
                pending = [
                    check
                    for check in checks
                    if str(check.get("result") or "").upper() == "PENDING"
                ]
                if not pending:
                    return True, checks
            if attempt + 1 < attempts:
                time.sleep(8)
        return False, []

    def process(self, job: dict[str, Any]) -> None:
        try:
            self._process(job)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Submit job %s failed", job["id"])
            self.queue.mark_failed(job["id"], str(exc), retry=False)

    def _process(self, job: dict[str, Any]) -> None:
        payload = self._payload(job)
        alpha_id = payload.get("alpha_id")
        if not alpha_id:
            raise ValueError("Submit job missing alpha_id")
        alpha = get_alpha(self.config, alpha_id)
        if not alpha:
            raise ValueError(f"Alpha not found: {alpha_id}")
        platform_alpha_id = payload.get("platform_alpha_id") or alpha.get("platform_alpha_id")
        if not platform_alpha_id:
            raise ValueError(f"Alpha {alpha_id} has no platform_alpha_id")

        if has_submitted(self.config, platform_alpha_id):
            raise ValueError(f"Alpha {platform_alpha_id} has already been submitted")

        evaluation = get_latest_evaluation(self.config, alpha_id)
        tier = (evaluation or {}).get("tier") or payload.get("tier")
        if tier not in {"A", "B"}:
            raise ValueError(f"Alpha {alpha_id} is not submit-ready (tier={tier})")

        pool = alpha.get("pool")
        if pool == POWER_POOL:
            theme_settings = loads(alpha.get("settings_json"), {}) or {}
            if not matched_themes(self.config, theme_settings, include_power_pool=True):
                # A pure Power Pool Alpha must match an active theme. When the
                # current theme is GLB/D1, a USA Alpha can only go the Regular
                # route; tagging it PP just yields PURE_POWER_POOL_THEME FAIL.
                logger.info(
                    "No active theme matches %s; submitting as Regular",
                    platform_alpha_id,
                )
                pool = REGULAR
        if pool == REGULAR:
            current = self.client().get_alpha(platform_alpha_id) or {}
            current_tags = list(current.get("tags") or [])
            if "PowerPoolSelected" in current_tags:
                self.client().patch_alpha_properties(
                    platform_alpha_id,
                    tags=[tag for tag in current_tags if tag != "PowerPoolSelected"],
                )
                logger.info("Removed PowerPoolSelected tag from %s", platform_alpha_id)
        if pool == POWER_POOL:
            pp_checks: dict[str, dict[str, Any]] = {}
            for row in get_checks(self.config, alpha_id):
                pp_checks[str(row.get("name"))] = row
            correlation_ok, correlation_reason = power_pool_correlation_ok(
                list(pp_checks.values()),
                float((evaluation or {}).get("sharpe") or 0.0),
            )
            if not correlation_ok:
                # POWER_POOL_CORRELATION only gates the Power Pool competition
                # pool. The Alpha can still be submitted as a Regular Alpha when
                # its regular correlation checks pass, so do not throw away a
                # submittable factor because of a PP-only warning.
                if bool(
                    self.config.get("submission.submit_regular_when_pp_blocked", True)
                ):
                    logger.warning(
                        "PP correlation blocks %s (%s); submitting as Regular",
                        platform_alpha_id,
                        correlation_reason,
                    )
                    pool = REGULAR
                else:
                    raise ValueError(
                        correlation_reason or "Power Pool correlation is too high"
                    )
            raw = get_latest_simulation_result(self.config, alpha_id) or {}
            candidate = get_candidate_for_alpha(self.config, alpha_id) or {}
            settings = loads(alpha.get("settings_json"), {}) or {}
            operator_names = self.operator_names()
            expression = alpha.get("expression") or ""
            fields = sorted(expression_fields(expression, operator_names))

            current_alpha = self.client().get_alpha(platform_alpha_id) or {}
            existing_tags = list(current_alpha.get("tags") or [])
            existing_description = str(
                ((current_alpha.get("regular") or {}).get("description") or "")
            )
            # Editing an Alpha resets its platform checks to PENDING, so never
            # rewrite metadata that is already valid. A human-written
            # description is kept verbatim.
            metadata_ok = "PowerPoolSelected" in existing_tags and not (
                validate_power_pool_description(existing_description)
            )
            if not metadata_ok:
                description = description_template(
                    expression=expression,
                    evaluation=evaluation,
                    alpha_details=current_alpha,
                    operator_names=operator_names,
                    hypothesis=candidate.get("hypothesis"),
                    field_descriptions=self.field_descriptions(fields, settings),
                    operator_definitions=self.operator_definitions(),
                    force=False,
                )
                problems = validate_power_pool_description(description)
                if problems:
                    raise ValueError(
                        f"Power Pool description is invalid: {problems}"
                    )
                tags = sorted(set(existing_tags) | {"PowerPoolSelected"})
                self.client().patch_alpha_properties(
                    platform_alpha_id,
                    description=description,
                    tags=tags,
                )

            # Verify the platform actually stored both the description and the
            # tag. Never submit a Power Pool alpha without them.
            refreshed = self.client().get_alpha(platform_alpha_id)
            actual_description = str(((refreshed.get("regular") or {}).get("description") or ""))
            actual_tags = list(refreshed.get("tags") or [])
            problems = validate_power_pool_description(actual_description)
            if problems or "PowerPoolSelected" not in actual_tags:
                raise ValueError(
                    "Power Pool metadata was not applied: "
                    f"{problems or 'missing PowerPoolSelected tag'} (tags={actual_tags})"
                )
            logger.info(
                "Verified PowerPoolSelected + %s-char description for %s",
                len(actual_description),
                platform_alpha_id,
            )

        dry_run = bool(payload.get("dry_run", True))
        submission_id = create_submission(
            self.config,
            alpha_id,
            platform_alpha_id,
            tier,
            check_snapshot=evaluation,
        )

        if dry_run:
            update_submission(
                self.config,
                submission_id,
                "DRY_RUN",
                platform_response={"dry_run": True, "tier": tier},
            )
            self.queue.mark_succeeded(
                job["id"],
                {"dry_run": True, "submission_id": submission_id, "tier": tier},
            )
            logger.info("Dry-run submission %s for %s (tier %s)", submission_id, platform_alpha_id, tier)
            return

        # The platform computes the submission correlations on demand. Posting
        # /submit while they are PENDING returns 2xx but never applies, which is
        # how "platform did not submit (status=UNSUBMITTED)" happened. Wait for
        # the check payload first and defer the job instead of failing it.
        checks_ready, platform_checks = self._fetch_checks(platform_alpha_id)
        if not checks_ready:
            next_poll = (utc_now() + timedelta(seconds=300)).isoformat(
                timespec="seconds"
            )
            # A deferral is not a rejection: do not trigger the 24h cooldown.
            update_submission(
                self.config,
                submission_id,
                "PENDING",
                reject_reason="deferred: platform checks still pending",
            )
            self.queue.mark_waiting(
                job["id"], next_poll, detail={"reason": "checks_pending"}
            )
            logger.info("Submission %s deferred: checks still pending", platform_alpha_id)
            return

        exempt = POWER_POOL_EXEMPT_CHECKS if pool == POWER_POOL else set()
        # A theme membership FAIL is a hard block even though it carries no
        # numeric value: the post-Orthogonal-theme experience is that an Alpha
        # can pass every Sharpe gate and still miss the campaign entirely.
        blocked = blocking_checks(
            platform_checks,
            exempt=exempt,
            strict_names={"PURE_POWER_POOL_THEME"} | THEME_MATCH_CHECKS,
        )
        if blocked:
            reason = blocking_reason(blocked)
            update_submission(
                self.config,
                submission_id,
                "REJECTED",
                reject_reason=reason[:500],
            )
            set_alpha_status(
                self.config,
                alpha_id,
                "EVALUATED",
                decision="hold",
                decision_reason=reason[:300],
            )
            self.queue.mark_failed(job["id"], reason, retry=False)
            logger.warning(
                "Submission pre-screen skipped %s: %s", platform_alpha_id, reason
            )
            return

        update_submission(self.config, submission_id, "SUBMITTING")
        try:
            response = self.client().submit_alpha(platform_alpha_id)
        except PlatformError as exc:
            failed = _failed_check_names(getattr(exc, "body", "") or "")
            reason = (
                f"submission blocked: {', '.join(failed)}"
                if failed
                else f"submission blocked: {exc}"
            )
            update_submission(
                self.config,
                submission_id,
                "REJECTED",
                platform_response=getattr(exc, "body", "")[:2000],
                reject_reason=reason[:500],
            )
            # Keep the Alpha alive: a check failure can be repaired and retried
            # after the submission cooldown. Do not kill the factor.
            set_alpha_status(
                self.config,
                alpha_id,
                "EVALUATED",
                decision="hold",
                decision_reason=reason[:300],
            )
            self.queue.mark_failed(job["id"], reason, retry=False)
            logger.warning("Submission blocked for %s: %s", platform_alpha_id, reason)
            return
        body: Any
        try:
            body = response.json()
        except ValueError:
            body = response.text[:2000]

        if 200 <= response.status_code < 300:
            # A 2xx from /submit does not always mean the alpha entered OS.
            # The platform applies the submission asynchronously and reports the
            # verdict on the Location header, so follow it before checking the
            # alpha status.
            response = self._await_submit_result(response)
            if response.status_code >= 400:
                failed = _failed_check_names(response.text or "")
                reason = (
                    f"submission blocked: {', '.join(failed)}"
                    if failed
                    else f"submission blocked: HTTP {response.status_code}"
                )
                update_submission(
                    self.config,
                    submission_id,
                    "REJECTED",
                    platform_response=(response.text or "")[:2000],
                    reject_reason=reason[:500],
                )
                set_alpha_status(
                    self.config,
                    alpha_id,
                    "EVALUATED",
                    decision="hold",
                    decision_reason=reason[:300],
                )
                self.queue.mark_failed(job["id"], reason, retry=False)
                logger.warning(
                    "Submission blocked for %s: %s", platform_alpha_id, reason
                )
                return
            # The platform applies the submission asynchronously, so poll for
            # a short window before recording a rejection.
            deadline = time.time() + 90
            refreshed: dict[str, Any] = {}
            submitted = False
            platform_status = ""
            while time.time() < deadline:
                try:
                    refreshed = self.client().get_alpha(platform_alpha_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Could not verify submission for %s: %s", platform_alpha_id, exc)
                    refreshed = {}
                platform_status = str(refreshed.get("status") or "").upper()
                if refreshed.get("dateSubmitted") or platform_status in {
                    "SUBMITTED",
                    "ACTIVE",
                    "OS",
                }:
                    submitted = True
                    break
                time.sleep(5)
            if not submitted:
                reason = f"platform did not submit (status={platform_status or 'unknown'})"
                update_submission(
                    self.config,
                    submission_id,
                    "REJECTED",
                    platform_response=body,
                    reject_reason=reason,
                )
                set_alpha_status(
                    self.config,
                    alpha_id,
                    "REJECTED",
                    decision="kill",
                    decision_reason=f"submission rejected: {reason}",
                )
                self.queue.mark_failed(job["id"], reason, retry=False)
                logger.warning("Submission not applied for %s: %s", platform_alpha_id, reason)
                return

            update_submission(
                self.config,
                submission_id,
                "SUBMITTED",
                submitted_at=utc_now_iso(),
                platform_response=body,
            )
            set_alpha_status(self.config, alpha_id, "SUBMITTED")
            pyramids_lit = 0
            with connection(self.config) as conn:
                row = conn.execute(
                    "SELECT result FROM checks WHERE alpha_id = ? AND name = 'MATCHES_PYRAMID' "
                    "ORDER BY id DESC LIMIT 1",
                    (alpha_id,),
                ).fetchone()
                if row and str(row["result"]).upper() == "PASS":
                    pyramids_lit = 1
            record_submitted(self.config, alpha.get("direction_id"), pyramids_lit=pyramids_lit)
            try:
                from ..evaluation.local_correlation import save_submitted_pnl

                save_submitted_pnl(
                    self.config, platform_alpha_id, refreshed, client=self.client()
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Could not persist submitted PnL for %s", platform_alpha_id, exc_info=True
                )
            self.queue.mark_succeeded(
                job["id"],
                {"submission_id": submission_id, "tier": tier, "response": body},
            )
            logger.info("Submitted %s (tier %s, pyramids_lit=%s)", platform_alpha_id, tier, pyramids_lit)
        else:
            update_submission(
                self.config,
                submission_id,
                "REJECTED",
                platform_response=body,
                reject_reason=str(body)[:1000],
            )
            self.queue.mark_failed(
                job["id"],
                f"Submission rejected: HTTP {response.status_code}: {str(body)[:500]}",
                retry=False,
            )

    def run_once(self, max_jobs: int | None = None) -> int:
        processed = 0
        while max_jobs is None or processed < max_jobs:
            job = self.queue.claim_next([JOB_SUBMIT]) or self.queue.claim_next_waiting(
                [JOB_SUBMIT]
            )
            if job is None:
                break
            self.process(job)
            processed += 1
        return processed

    def _thread_loop(self) -> None:
        while not self._stop.is_set():
            job = self.queue.claim_next([JOB_SUBMIT]) or self.queue.claim_next_waiting(
                [JOB_SUBMIT]
            )
            if job is None:
                time.sleep(2.0)
                continue
            self.process(job)

    def run_forever(self) -> None:
        logger.info("Starting submit worker")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(self._thread_loop)
            try:
                while not self._stop.is_set():
                    time.sleep(1.0)
            except KeyboardInterrupt:
                self.stop()
        logger.info("Submit worker stopped")

    def stop(self) -> None:
        self._stop.set()
