"""SuperAlpha variant planning, evaluation, submission, and OS monitoring."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import Config
from ..db.connection import connection, transaction
from ..evaluation.correlation import summarize
from ..evaluation.precheck import blocking_checks, blocking_reason
from ..jobs.queue import JOB_SUPER_SIMULATE, JOB_SUPER_SUBMIT, JobQueue
from ..logging import get_logger
from ..platform.client import PlatformClient
from ..utils.json import dumps, loads
from ..utils.time import date_local, parse_iso, utc_now_iso

logger = get_logger("research.superalpha_flow")

SELECTIONS = (
    "own && (turnover < 0.15)",
    "own && (turnover < 0.3)",
    "own && (turnover < 0.5)",
    "own && (operator_count < 8)",
    "own && (operator_count < 15)",
    "own && (operator_count < 20)",
    "own && (self_correlation <= 0.2)",
    "own && (self_correlation <= 0.4)",
    "own && (prod_correlation <= 0.3)",
    "own && (prod_correlation < 0.7)",
    "own && (neutralization != 'CROWDING')",
    "own && (neutralization == 'SECTOR')",
    "own && (neutralization == 'INDUSTRY')",
    "own && (neutralization == 'STATISTICAL')",
    'own && (in(tags, "PowerPoolSelected"))',
    'own && (in(classifications, "POWER_POOL"))',
    'own && (in(datacategories, "pv"))',
    'own && (in(datacategories, "analyst"))',
    'own && (in(datacategories, "news"))',
    'own && (in(datacategories, "option"))',
    'own && (in(datacategories, "fundamental"))',
    "own && (universe_size >= 1000)",
)
COMBOS = (
    "1",
    "combo_a(alpha)",
    "combo_a(alpha,mode='algo2')",
    "combo_a(alpha, mode='algo1')",
    "combo_a(alpha, mode='algo2')",
)


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _region_specs(config: Config) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    for item in config.get("superalpha.regions") or []:
        if isinstance(item, dict):
            specs.append(
                {
                    "region": str(item.get("region") or "USA"),
                    "delay": int(item.get("delay") or 1),
                    "universe": str(item.get("universe") or "TOP3000"),
                }
            )
        elif isinstance(item, str):
            parts = item.split("/")
            if len(parts) >= 3:
                specs.append(
                    {
                        "region": parts[0],
                        "delay": int(parts[1].lstrip("D") or 1),
                        "universe": parts[2],
                    }
                )
    return specs


def variant_hash(
    region: str,
    delay: int,
    universe: str,
    selection: str,
    combo: str,
    settings: dict[str, Any],
) -> str:
    payload = dumps(
        {
            "region": region,
            "delay": delay,
            "universe": universe,
            "selection": selection,
            "combo": combo,
            "settings": settings,
        }
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def generate_variants(config: Config) -> list[dict[str, Any]]:
    from .superalpha import list_components

    valid_specs: list[tuple[dict[str, Any], int]] = []
    for spec in _region_specs(config):
        components = list_components(
            config,
            region=spec["region"],
            delay=spec["delay"],
            universe=spec["universe"],
        )
        if len(components) < int(config.get("superalpha.min_components", 8)):
            logger.info(
                "SuperAlpha skip %s/D%s/%s: only %s components",
                spec["region"],
                spec["delay"],
                spec["universe"],
                len(components),
            )
            continue
        valid_specs.append((spec, len(components)))
    variants: list[dict[str, Any]] = []
    if not valid_specs:
        return variants
    combos = COMBOS[:4]
    for selection in SELECTIONS[:8]:
        # Round-robin combos and regions so each selection contributes a
        # different combo/region mix to the batch.
        for index in range(max(len(combos), len(valid_specs))):
            combo = combos[index % len(combos)]
            spec, component_count = valid_specs[index % len(valid_specs)]
            settings = {
                "instrumentType": "EQUITY",
                "region": spec["region"],
                "universe": spec["universe"],
                "delay": spec["delay"],
                "decay": 6,
                "neutralization": "SECTOR",
                "truncation": 0.01,
                "pasteurization": "ON",
                "unitHandling": "VERIFY",
                "nanHandling": "OFF",
                "selectionHandling": "POSITIVE",
                "selectionLimit": 12,
                "maxTrade": "OFF",
                "maxPosition": "OFF",
                "language": "FASTEXPR",
                "visualization": False,
                "testPeriod": "P2Y",
                "componentActivation": "IS",
                "simulationMode": "FULL",
            }
            digest = variant_hash(
                spec["region"], spec["delay"], spec["universe"], selection, combo, settings
            )
            variants.append(
                {
                    "id": f"SAV-{digest[:12]}",
                    "hash": digest,
                    "region": spec["region"],
                    "delay": spec["delay"],
                    "universe": spec["universe"],
                    "selection": selection,
                    "combo": combo,
                    "settings": settings,
                    "components": component_count,
                }
            )
    return variants


def enqueue_variants(config: Config, variants: list[dict[str, Any]], limit: int = 6) -> int:
    max_pending = int(config.get("superalpha.max_pending", 9))
    max_per_selection = int(config.get("superalpha.max_per_selection_family", 4))
    queue = JobQueue(config)
    enqueued = 0
    now = utc_now_iso()
    jobs: list[dict[str, Any]] = []
    selection_counts: dict[str, int] = {}
    with transaction(config) as conn:
        pending = conn.execute(
            "SELECT COUNT(*) AS n FROM superalpha_variants WHERE status IN ('QUEUED','RUNNING')"
        ).fetchone()["n"]
        for variant in variants:
            if enqueued >= limit or int(pending) >= max_pending:
                break
            selection = str(variant.get("selection") or "")
            if max_per_selection > 0 and selection_counts.get(selection, 0) >= max_per_selection:
                continue
            existing = conn.execute(
                "SELECT 1 FROM superalpha_variants WHERE hash = ?", (variant["hash"],)
            ).fetchone()
            if existing:
                continue
            selection_counts[selection] = selection_counts.get(selection, 0) + 1
            conn.execute(
                """
                INSERT INTO superalpha_variants(
                    id, hash, region, delay, universe, selection, combo,
                    settings_json, status, rationale, expected, source,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?)
                """,
                (
                    variant["id"],
                    variant["hash"],
                    variant["region"],
                    variant["delay"],
                    variant["universe"],
                    variant["selection"],
                    variant["combo"],
                    dumps(variant["settings"]),
                    variant.get("rationale"),
                    variant.get("expected"),
                    variant.get("source", "grid"),
                    now,
                    now,
                ),
            )
            jobs.append(
                {
                    "variant_id": variant["id"],
                    "selection": variant["selection"],
                    "combo": variant["combo"],
                    "settings": variant["settings"],
                }
            )
            pending = int(pending) + 1
            enqueued += 1
    for job_payload in jobs:
        queue.enqueue(JOB_SUPER_SIMULATE, job_payload, priority=50)
    return enqueued


def expire_stale_variants(
    config: Config, max_age_hours: float | None = None
) -> int:
    """Reject QUEUED variants that never received a platform slot.

    A variant left in QUEUED for a day is dead weight: it counts against
    ``superalpha.max_pending`` so every new plan enqueues nothing, and its
    component set has usually drifted. The matching simulation jobs never
    reached the platform, so they are cancelled rather than counted.
    """
    hours = float(
        max_age_hours
        if max_age_hours is not None
        else config.get("superalpha.stale_queued_hours", 24)
    )
    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=max(1.0, hours))
    ).isoformat(timespec="seconds")
    now = utc_now_iso()
    with transaction(config) as conn:
        rows = conn.execute(
            "SELECT id FROM superalpha_variants WHERE status = 'QUEUED' AND created_at < ?",
            (cutoff,),
        ).fetchall()
        ids = [str(row["id"]) for row in rows]
        if not ids:
            return 0
        for variant_id in ids:
            conn.execute(
                "UPDATE superalpha_variants SET status = 'REJECTED', reason = ?, "
                "updated_at = ? WHERE id = ?",
                ("stale: never received a platform slot", now, variant_id),
            )
            conn.execute(
                "UPDATE jobs SET status = 'CANCELLED', finished_at = ? "
                "WHERE job_type = ? AND status IN ('QUEUED', 'RETRY') "
                "AND payload_json LIKE ?",
                (now, JOB_SUPER_SIMULATE, f'%"{variant_id}"%'),
            )
    logger.info("Expired %s stale SuperAlpha variants", len(ids))
    return len(ids)


def score_superalpha(details: dict[str, Any]) -> float:
    metrics = details.get("is") or {}
    checks = metrics.get("checks") or []

    def value(name: str) -> float | None:
        for check in checks:
            if check.get("name") == name:
                try:
                    return float(check.get("value"))
                except (TypeError, ValueError):
                    return None
        return None

    sharpe = float(metrics.get("sharpe") or 0.0)
    fitness = float(metrics.get("fitness") or 0.0)
    self_corr = value("SELF_CORRELATION") or 0.0
    prod_corr = value("PROD_CORRELATION") or 0.0
    return (
        0.30 * _clamp(sharpe / 3.0)
        + 0.25 * _clamp(fitness / 2.0)
        + 0.20 * _clamp(1.0 - self_corr / 0.7)
        + 0.15 * _clamp(1.0 - prod_corr / 0.7)
    )


def _set_variant_status(config: Config, alpha_id: str, status: str, score: float | None = None, reason: str | None = None) -> None:
    with transaction(config) as conn:
        conn.execute(
            "UPDATE superalpha_variants SET status = ?, score = COALESCE(?, score), "
            "reason = COALESCE(?, reason), updated_at = ? WHERE alpha_id = ? OR id = ?",
            (status, score, reason, utc_now_iso(), alpha_id, alpha_id),
        )


def evaluate_superalpha(config: Config, alpha_id: str) -> dict[str, Any]:
    from .superalpha import record_superalpha

    client = PlatformClient.from_config(config)
    client.ensure_authenticated()
    details = client.get_alpha(alpha_id)
    _ensure_descriptions(client, alpha_id, details)
    response = client.request_once("GET", client._url(f"/alphas/{alpha_id}/check"))
    if response.status_code != 200 or not response.text.strip() or response.headers.get("Retry-After"):
        return {"status": "pending", "alpha_id": alpha_id}
    checks = (response.json().get("is") or {}).get("checks") or []
    # SuperAlpha correlations often stay PENDING until submission. Try the
    # dedicated endpoints anyway; when they resolve we can reject a variant
    # before spending a submission attempt.
    thresholds = {
        "self": float(config.get("superalpha.max_self_correlation", 0.75)),
        "prod": float(config.get("superalpha.max_prod_correlation", 0.7)),
    }
    check_results = {
        str(check.get("name")): str(check.get("result") or "").upper()
        for check in checks
    }
    for kind, name in (("self", "SELF_CORRELATION"), ("prod", "PROD_CORRELATION")):
        if check_results.get(name) == "PASS":
            # The platform's own verdict wins over our threshold.
            continue
        try:
            data = client.get_correlation_once(alpha_id, kind)
        except Exception:  # noqa: BLE001
            data = None
        if data is None:
            continue
        summary = summarize(data)
        value = summary.get("max")
        try:
            number = float(value) if value is not None else None
        except (TypeError, ValueError):
            number = None
        threshold = thresholds[kind]
        if number is not None and number > threshold:
            reason = f"{name} max {number:.4f} > {threshold}"
            _set_variant_status(config, alpha_id, "REJECTED", reason=reason)
            return {"status": "rejected", "alpha_id": alpha_id, "reason": reason}
    hard = [
        check
        for check in checks
        if str(check.get("result") or "").upper() in {"FAIL", "ERROR"}
    ]
    # SuperAlpha correlation checks stay PENDING until the platform computes
    # them, which in practice only happens around submission. They are not a
    # quality FAIL, so do not block READY on them; the submit call is the final
    # validation and a rejection is recorded without re-checking.
    pending = [
        check
        for check in checks
        if str(check.get("result") or "").upper() == "PENDING"
        and str(check.get("name")) not in {"SELF_CORRELATION", "PROD_CORRELATION"}
    ]
    if pending:
        return {
            "status": "pending",
            "alpha_id": alpha_id,
            "pending": [str(check.get("name")) for check in pending],
        }
    quota_only = hard and all(
        str(check.get("name")) in {
            "SUPER_SUBMISSION",
            "COMBO_DESCRIPTION_LENGTH",
            "SELECTION_DESCRIPTION_LENGTH",
        }
        for check in hard
    )
    if quota_only:
        details = client.get_alpha(alpha_id)
        score = score_superalpha(details)
        _set_variant_status(
            config,
            alpha_id,
            "READY",
            score=score,
            reason="waiting for platform SuperAlpha daily quota",
        )
        return {"status": "ready_waiting_quota", "alpha_id": alpha_id, "score": score}
    if hard:
        reason = "hard check failure: " + ", ".join(str(check.get("name")) for check in hard)
        _set_variant_status(config, alpha_id, "REJECTED", reason=reason)
        return {"status": "rejected", "alpha_id": alpha_id, "reason": reason}

    details = client.get_alpha(alpha_id)
    record_superalpha(config, details)
    score = score_superalpha(details)
    _set_variant_status(config, alpha_id, "READY", score=score)
    if bool(config.get("superalpha.auto_submit", False)):
        JobQueue(config).enqueue(
            JOB_SUPER_SUBMIT,
            {"alpha_id": alpha_id, "score": score},
            idempotency_key=f"super-submit:{alpha_id}:{platform_day(config)}",
        )
    return {"status": "ready", "alpha_id": alpha_id, "score": score}


def platform_day(config: Config) -> str:
    """Current BRAIN day.

    The platform day rolls at 03:00 US/Eastern, not midnight. Using midnight
    made the worker try submissions against the previous day's exhausted quota
    for three hours every morning.
    """
    from zoneinfo import ZoneInfo

    platform_tz = ZoneInfo(str(config.get("superalpha.daily_reset_tz", "America/New_York")))
    reset_hour = int(config.get("superalpha.daily_reset_hour", 3))
    now = datetime.now(platform_tz)
    if now.hour < reset_hour:
        now -= timedelta(days=1)
    return now.strftime("%Y-%m-%d")


def daily_submission_count(config: Config) -> int:
    from zoneinfo import ZoneInfo

    platform_tz = ZoneInfo(str(config.get("superalpha.daily_reset_tz", "America/New_York")))
    today = platform_day(config)
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT submitted_at FROM superalphas WHERE submitted_at IS NOT NULL"
        ).fetchall()
    count = 0
    for row in rows:
        parsed = parse_iso(row["submitted_at"])
        if parsed is not None and parsed.astimezone(platform_tz).strftime("%Y-%m-%d") == today:
            count += 1
    return count


def _ensure_descriptions(client: PlatformClient, alpha_id: str, details: dict[str, Any]) -> None:
    selection = details.get("selection") or {}
    combo = details.get("combo") or {}
    sel_desc = str(selection.get("description") or "")
    combo_desc = str(combo.get("description") or "")
    if len(sel_desc) >= 100 and len(combo_desc) >= 100:
        return
    sel_text = (
        "Idea: Select submitted alphas that are low-turnover, simple and sufficiently "
        "differentiated from each other so the SuperAlpha stays robust and avoids crowded "
        "signals. Rationale for data used: selection uses alpha properties such as turnover, "
        "operator_count, self_correlation and prod_correlation. Rationale for operators used: "
        "Boolean AND and numeric comparisons rank and filter the eligible components."
    )
    combo_text = (
        "Idea: Combine the selected components with the platform combo operator, which weights "
        "them using historical risk-adjusted performance and correlation structure to improve "
        "robustness over equal weighting. Rationale for data used: the combo uses the components' "
        "historical PnL and risk statistics. Rationale for operators used: combo_a implements "
        "the platform's algorithmic weighting and keeps the final portfolio diversified."
    )
    client.request_once(
        "PATCH",
        client._url(f"/alphas/{alpha_id}"),
        json={
            "selection": {
                "code": selection.get("code"),
                "description": sel_text,
                "operatorCount": None,
            },
            "combo": {
                "code": combo.get("code"),
                "description": combo_text,
                "operatorCount": None,
            },
        },
        timeout=30,
    )


def submit_superalpha(config: Config, alpha_id: str) -> dict[str, Any]:
    from .superalpha import record_superalpha

    daily_max = int(config.get("superalpha.daily_max", 1))
    if daily_submission_count(config) >= daily_max:
        return {"status": "skipped", "reason": "daily superalpha submission limit reached"}
    client = PlatformClient.from_config(config)
    client.ensure_authenticated()
    details = client.get_alpha(alpha_id)
    if str(details.get("status") or "").upper() != "UNSUBMITTED":
        return {"status": "skipped", "reason": f"status is {details.get('status')}"}
    _ensure_descriptions(client, alpha_id, details)
    check_response = client.request_once("GET",
        client._url(f"/alphas/{alpha_id}/check"), timeout=30
    )
    if check_response.status_code == 200 and check_response.text.strip():
        checks = (check_response.json().get("is") or {}).get("checks") or []
        for check in checks:
            result = str(check.get("result") or "").upper()
            name = str(check.get("name"))
            if name == "SUPER_SUBMISSION" and result != "PASS":
                return {"status": "skipped", "reason": "platform SuperAlpha daily quota not available"}
            if result in {"FAIL", "ERROR"}:
                if name in {"SELF_CORRELATION", "PROD_CORRELATION"}:
                    # Correlations only grow as the submitted pool grows, so
                    # this variant is permanently unsubmittable. Stop picking
                    # it every retry window.
                    reason = f"{name}={result}"
                    _set_variant_status(config, alpha_id, "REJECTED", reason=reason)
                    logger.info("SuperAlpha %s rejected before submit: %s", alpha_id, reason)
                    return {"status": "rejected", "reason": reason}
                return {"status": "skipped", "reason": f"check {name} is {result}"}
            if result == "PENDING" and name not in {
                "SELF_CORRELATION",
                "PROD_CORRELATION",
            }:
                return {"status": "skipped", "reason": f"check {name} is pending"}
    # Use the platform check payload to screen; do not "hard trial" /submit
    # while the metric checks are still pending, because repeated 403s only add
    # to the API rate limit.
    try:
        check_response = client.request_once(
            "GET", client._url(f"/alphas/{alpha_id}/check"), timeout=30
        )
    except Exception:  # noqa: BLE001
        check_response = None
    checks: list[dict[str, Any]] = []
    if (
        check_response is not None
        and check_response.status_code == 200
        and check_response.text.strip()
    ):
        try:
            checks = (check_response.json().get("is") or {}).get("checks") or []
        except ValueError:
            checks = []
    if not checks:
        return {"status": "pending", "reason": "platform check payload not ready"}

    blocked = blocking_checks(checks)
    if blocked:
        reason = blocking_reason(blocked)
        _set_variant_status(config, alpha_id, "REJECTED", reason=reason[:400])
        logger.info("SuperAlpha %s rejected before submit: %s", alpha_id, reason)
        return {"status": "rejected", "reason": reason}

    for check in checks:
        name = str(check.get("name") or "")
        result = str(check.get("result") or "").upper()
        if name == "SUPER_SUBMISSION":
            if result == "FAIL":
                return {
                    "status": "skipped",
                    "reason": "platform SuperAlpha daily quota not available",
                }
            continue
        if result in {"SELF_CORRELATION", "PROD_CORRELATION"}:
            continue
        if result == "PENDING":
            return {"status": "pending", "reason": f"check {name} is pending"}
        if result in {"FAIL", "ERROR"}:
            return {"status": "skipped", "reason": f"check {name} is {result}"}

    # /submit is asynchronous: 201 + Retry-After + Location, and the verdict
    # (200 or a 403 with the failing checks) only arrives on that Location.
    location = response.headers.get("Location")
    deadline = time.time() + 180
    while location and time.time() < deadline:
        try:
            retry_after = float(response.headers.get("Retry-After") or 2)
        except (TypeError, ValueError):
            retry_after = 2.0
        time.sleep(min(max(retry_after, 1.0), 10.0))
        response = client.request_once("GET", location, timeout=60)
        if response.status_code >= 400:
            break
        if not response.headers.get("Retry-After"):
            break
    if response.status_code >= 400:
        failures: list[str] = []
        try:
            payload = response.json()
            checks = (payload.get("is") or {}).get("checks") or []
            failures = [
                f"{check.get('name')}={check.get('result')} {check.get('value')}"
                for check in checks
                if str(check.get("result") or "").upper() in {"FAIL", "ERROR"}
            ]
        except ValueError:
            pass
        reason = "submission blocked: " + ", ".join(failures) if failures else (
            f"submission blocked: HTTP {response.status_code}"
        )
        _set_variant_status(config, alpha_id, "REJECTED", reason=reason[:400])
        return {"status": "rejected", "http": response.status_code, "reason": reason}
    deadline = time.time() + 60
    final = details
    while time.time() < deadline:
        time.sleep(5)
        final = client.get_alpha(alpha_id)
        if final.get("dateSubmitted") or str(final.get("status")).upper() in {
            "SUBMITTED",
            "ACTIVE",
            "OS",
        }:
            break
    record_superalpha(config, final)
    submitted = bool(final.get("dateSubmitted")) or str(final.get("status")).upper() in {
        "SUBMITTED",
        "ACTIVE",
        "OS",
    }
    if not submitted:
        reason = "platform did not enter OS"
        try:
            check_response = client.request_once("GET",
                client._url(f"/alphas/{alpha_id}/check"), timeout=30
            )
            if check_response.status_code == 200 and check_response.text.strip():
                checks = (check_response.json().get("is") or {}).get("checks") or []
                failures = [
                    f"{check.get('name')}={check.get('result')} {check.get('value')}"
                    for check in checks
                    if str(check.get("result") or "").upper() in {"FAIL", "ERROR"}
                ]
                if failures:
                    reason += ": " + ", ".join(failures)
        except Exception:  # noqa: BLE001
            pass
        _set_variant_status(config, alpha_id, "REJECTED", reason=reason)
        return {"status": "rejected", "reason": reason, "body": body}
    with transaction(config) as conn:
        conn.execute(
            "UPDATE superalphas SET submitted_at = ?, updated_at = ? WHERE id = ?",
            (utc_now_iso(), utc_now_iso(), alpha_id),
        )
        conn.execute(
            "UPDATE superalpha_variants SET status = 'SUBMITTED', reason = 'submitted', updated_at = ? WHERE alpha_id = ?",
            (utc_now_iso(), alpha_id),
        )
    return {"status": "submitted", "alpha_id": alpha_id, "dateSubmitted": final.get("dateSubmitted")}


def _post_submit_and_follow(
    client: PlatformClient, alpha_id: str, timeout: float = 180.0
) -> dict[str, Any]:
    """Submit one SuperAlpha and follow the async Location to its verdict."""
    response = client.request_once(
        "POST", client._url(f"/alphas/{alpha_id}/submit"), timeout=60
    )
    if not (200 <= response.status_code < 300):
        return {
            "submitted": False,
            "reason": f"submission blocked: HTTP {response.status_code}",
        }
    location = response.headers.get("Location")
    deadline = time.time() + timeout
    while location and time.time() < deadline:
        try:
            retry_after = float(response.headers.get("Retry-After") or 2)
        except (TypeError, ValueError):
            retry_after = 2.0
        time.sleep(min(max(retry_after, 1.0), 10.0))
        try:
            response = client.request_once("GET", location, timeout=60)
        except Exception:  # noqa: BLE001
            continue
        if response.status_code >= 400:
            break
        if not response.headers.get("Retry-After"):
            break
    if response.status_code >= 400:
        failures: list[str] = []
        try:
            payload = response.json()
            checks = (payload.get("is") or {}).get("checks") or []
            failures = [
                f"{check.get('name')}={check.get('result')} {check.get('value')}"
                for check in checks
                if str(check.get("result") or "").upper() in {"FAIL", "ERROR"}
            ]
        except ValueError:
            pass
        reason = (
            "submission blocked: " + ", ".join(failures)
            if failures
            else f"submission blocked: HTTP {response.status_code}"
        )
        return {"submitted": False, "reason": reason}
    time.sleep(5)
    details = client.get_alpha(alpha_id)
    submitted = bool(details.get("dateSubmitted")) or str(details.get("status")).upper() in {
        "SUBMITTED",
        "ACTIVE",
        "OS",
    }
    return {
        "submitted": submitted,
        "details": details,
        "reason": "" if submitted else "platform did not enter OS",
    }


def submit_best_unsubmitted(config: Config, *, limit: int = 3) -> dict[str, Any]:
    """Submit the strongest unsubmitted SuperAlpha when no READY variant exists.

    Older simulations with strong IS metrics are otherwise never retried, so the
    daily SuperAlpha slot goes unused even though several candidates would pass.
    Each attempt follows the async Location and records the failing checks.
    """
    daily_max = int(config.get("superalpha.daily_max", 1))
    if daily_submission_count(config) >= daily_max:
        return {"status": "skipped", "reason": "daily quota used"}
    client = PlatformClient.from_config(config)
    client.ensure_authenticated()
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT id, sharpe FROM superalphas "
            "WHERE status = 'UNSUBMITTED' AND submitted_at IS NULL "
            "ORDER BY sharpe DESC, fitness DESC LIMIT ?",
            (max(limit * 3, limit),),
        ).fetchall()
    attempts = 0
    for row in rows:
        if attempts >= limit or daily_submission_count(config) >= daily_max:
            break
        attempts += 1
        alpha_id = str(row["id"])
        try:
            details = client.get_alpha(alpha_id)
        except Exception:  # noqa: BLE001
            continue
        if details.get("dateSubmitted") or str(details.get("status")).upper() in {
            "SUBMITTED",
            "ACTIVE",
            "OS",
        }:
            continue
        # Screen on the check payload first. A hard trial while SELF/PROD are
        # still PENDING only adds 403s and rate-limit pressure.
        try:
            response = client.request_once(
                "GET", client._url(f"/alphas/{alpha_id}/check"), timeout=30
            )
        except Exception:  # noqa: BLE001
            response = None
        checks: list[dict[str, Any]] = []
        if (
            response is not None
            and response.status_code == 200
            and response.text.strip()
        ):
            try:
                checks = (response.json().get("is") or {}).get("checks") or []
            except ValueError:
                checks = []
        if not checks:
            continue
        blocked = blocking_checks(checks)
        if blocked:
            reason = blocking_reason(blocked)
            with transaction(config) as conn:
                conn.execute(
                    "UPDATE superalphas SET status = 'REJECTED', checks_json = ?, "
                    "updated_at = ? WHERE id = ?",
                    (dumps({"reason": reason}), utc_now_iso(), alpha_id),
                )
            logger.info("SuperAlpha fallback rejected %s: %s", alpha_id, reason)
            continue
        if any(
            str(check.get("result") or "").upper() == "PENDING"
            and str(check.get("name")) in {"SELF_CORRELATION", "PROD_CORRELATION"}
            for check in checks
        ):
            continue
        result = _post_submit_and_follow(client, alpha_id)
        if result.get("submitted"):
            record_superalpha(config, result["details"])
            with transaction(config) as conn:
                conn.execute(
                    "UPDATE superalphas SET status = 'SUBMITTED', submitted_at = ?, "
                    "updated_at = ? WHERE id = ?",
                    (
                        result["details"].get("dateSubmitted") or utc_now_iso(),
                        utc_now_iso(),
                        alpha_id,
                    ),
                )
            logger.info("SuperAlpha fallback submitted %s", alpha_id)
            return {"status": "submitted", "alpha_id": alpha_id}
        with transaction(config) as conn:
            conn.execute(
                "UPDATE superalphas SET status = 'REJECTED', checks_json = ?, "
                "updated_at = ? WHERE id = ?",
                (dumps({"reason": result.get("reason")}), utc_now_iso(), alpha_id),
            )
        logger.info(
            "SuperAlpha fallback rejected %s: %s", alpha_id, result.get("reason")
        )
    return {"status": "none", "attempts": attempts}


def monitor_superalphas(config: Config) -> int:
    from .superalpha import record_superalpha

    client = PlatformClient.from_config(config)
    client.ensure_authenticated()
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT id FROM superalphas WHERE status IN ('SUBMITTED','ACTIVE')"
        ).fetchall()
    updated = 0
    for row in rows:
        try:
            details = client.get_alpha(row["id"])
            record_superalpha(config, details)
            updated += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("SuperAlpha OS refresh failed for %s: %s", row["id"], exc)
    return updated
