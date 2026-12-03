"""Autonomy controller / daily scheduler."""

from __future__ import annotations

import json
import math
import os
import signal
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .agents.service import engineer_expressions, run_director
from .agents.state import cleanup_agent_states, read_agent_states
from .config import Config
from .db.alphas import get_latest_simulation_result, set_alpha_status
from .db.candidates import (
    claim_batches,
    link_candidate_alpha,
    mark_candidate_status,
    reconcile_failed_simulations,
    reconcile_stale,
)
from .db.checks import save_evaluation
from .db.knowledge import link_ideas
from .expressions.arity import build_specs, validate_arity
from .db.connection import connection, transaction
from .evaluation.scoring import score_alpha
from .expressions.lint import lint_expression
from .expressions.templates import generate_exploration_expressions, generate_expressions
from .jobs.check_worker import CheckWorker
from .jobs.queue import (
    JOB_CHECK,
    JOB_SIMULATE_BATCH,
    JOB_SUBMIT,
    JobQueue,
    active_simulation_slots,
    simulation_cooldown,
)
from .jobs.service import submit_batch
from .jobs.research_worker import ResearchWorker
from .jobs.sim_worker import SimWorker
from .jobs.submit_worker import SubmitWorker
from .jobs.superalpha_worker import SuperAlphaWorker
from .spc.worker import SPCWorker
from .llm.schedule import llm_allowed
from .logging import get_logger
from .notifications import alert
from .platform.client import PlatformClient
from .policies import budget, osmosis, quota, quota_feedback, runtime_control, submission
from .policies.direction import recompute_direction_stats
from .reporting.curator import curate_daily
from .research.brief import run_brief
from .research.matrix import scan as scan_matrix
from .research.themes import active_themes
from .reporting.generate import (
    generate_cycle_report,
    generate_direction_report,
    generate_monthly_report,
    generate_weekly_report,
)
from .policies.direction import (
    STATUS_ACTIVE,
    STATUS_CANDIDATE,
    activate_direction,
    create_direction,
    evaluate_switch,
    get_active_direction,
    list_directions,
    switch_to,
)
from .utils.json import dumps, loads
from .utils.time import date_local, local_now, parse_iso, utc_now, utc_now_iso

logger = get_logger("scheduler")

_NEUTRALIZATIONS = ("NONE", "INDUSTRY", "SUBINDUSTRY", "MARKET")
_DECAYS = (0, 4, 10)


def _local_midnight_utc() -> str:
    now = local_now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).isoformat(timespec="seconds")


class Scheduler:
    def __init__(self, config: Config, *, dry_run: bool = False):
        self.config = config
        self.dry_run = dry_run
        self.queue = JobQueue(config)
        self.state_path = config.data_dir / "scheduler_state.json"
        self.pause_path = config.data_dir / "PAUSED"
        self._stop = threading.Event()
        self._workers: list[Any] = []
        self._state = self._load_state()
        self._operator_specs = None
        self._director_pool = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="wq-director"
        )
        self._director_future: Future | None = None
        self._director_lock = threading.Lock()
        self._osmosis_pool = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="wq-osmosis"
        )
        self._osmosis_future: Future | None = None
        self._osmosis_lock = threading.Lock()

    # --- state --------------------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                return loads(self.state_path.read_text(encoding="utf-8"), {}) or {}
            except ValueError:
                return {}
        return {}

    def _save_state(self) -> None:
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(dumps(self._state), encoding="utf-8")

    def paused(self) -> bool:
        return self.pause_path.exists()

    def pause(self) -> None:
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.pause_path.write_text("paused\n", encoding="utf-8")
        logger.warning("Scheduler paused")

    def resume(self) -> None:
        if self.pause_path.exists():
            self.pause_path.unlink()
        logger.info("Scheduler resumed")

    def stop(self) -> None:
        self._stop.set()
        try:
            self._director_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001
            logger.debug("Director pool shutdown failed", exc_info=True)
        try:
            self._osmosis_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001
            logger.debug("Osmosis pool shutdown failed", exc_info=True)
        for worker in self._workers:
            try:
                worker.stop()
            except Exception:  # noqa: BLE001
                logger.debug("Worker stop failed", exc_info=True)

    # --- direction ----------------------------------------------------------

    def _research_regions(self) -> list[str]:
        return [
            str(item).upper()
            for item in (
                self.config.get("research.region_priority")
                or ["EUR", "GLB", "ASI", "USA"]
            )
        ]

    def _research_categories(self) -> list[str]:
        return [
            str(item).lower()
            for item in (
                self.config.get("research.category_rotation")
                or ["analyst", "fundamental", "model", "pv"]
            )
        ]

    def _region_universe(self, region: str) -> str:
        mapping = self.config.get("research.region_universes") or {}
        return str(
            mapping.get(region)
            or self.config.simulation_defaults.get("universe", "TOP3000")
        )

    def _research_region_cycle(self) -> list[str]:
        """Expand the region order into a weighted rotation.

        `region_priority` sets the order; `region_cycle_weights` repeats a
        region so the leading one (GLB, the current Power Pool theme) gets a
        larger share of new directions, not just an earlier position.
        """
        regions = self._research_regions()
        weights = self.config.get("research.region_cycle_weights") or {}
        sequence: list[str] = []
        for region in regions:
            try:
                weight = int(weights.get(region, 1))
            except (TypeError, ValueError):
                weight = 1
            if weight <= 0:
                # A zero weight removes the region from the rotation entirely.
                continue
            sequence.extend([region] * weight)
        return sequence or regions

    def ensure_direction(self) -> dict[str, Any] | None:
        active = get_active_direction(self.config)
        if active:
            return active

        candidates = list_directions(self.config, status=STATUS_CANDIDATE)
        if candidates:
            direction = activate_direction(self.config, candidates[0]["id"])
            logger.info("Activated candidate direction %s", direction["id"])
            return direction

        defaults = self.config.simulation_defaults
        region = self._research_regions()[0]
        family = self._research_categories()[0]
        delay = int(defaults.get("delay", 1))
        universe = self._region_universe(region)
        direction = create_direction(
            self.config,
            region=region,
            delay=delay,
            universe=universe,
            dataset_family=family,
            target_pyramids=[f"{region}/D{delay}/{family.upper()}"],
            hypothesis_family=family,
            thesis=f"Bootstrap direction: {region} {family}.",
            status=STATUS_ACTIVE,
        )
        logger.info("Created bootstrap direction %s", direction["id"])
        return direction

    def next_direction(self) -> dict[str, Any]:
        candidates = list_directions(self.config, status=STATUS_CANDIDATE)
        if candidates:
            return candidates[0]
        defaults = self.config.simulation_defaults
        regions = self._research_region_cycle()
        categories = self._research_categories()
        count = int(self._state.get("direction_count", 0))
        region = regions[count % len(regions)]
        family = categories[(count // len(regions)) % len(categories)]
        delay = int(defaults.get("delay", 1))
        universe = self._region_universe(region)
        direction = create_direction(
            self.config,
            region=region,
            delay=delay,
            universe=universe,
            dataset_family=family,
            target_pyramids=[f"{region}/D{delay}/{family.upper()}"],
            hypothesis_family=family,
            thesis=f"Auto-created next direction: {region} {family}.",
        )
        self._state["direction_count"] = count + 1
        return direction

    def check_switch(self, now: datetime | None = None) -> bool:
        active = get_active_direction(self.config)
        if not active:
            return False
        pinned = str(
            self.config.get("research.pinned_direction_region") or ""
        ).upper()
        if pinned and str(active.get("region") or "").upper() == pinned:
            return False
        last_check = parse_iso(self._state.get("last_switch_check"))
        now_dt = now or utc_now()
        if last_check and (now_dt - last_check).total_seconds() < 3600:
            return False
        self._state["last_switch_check"] = utc_now_iso()
        result = evaluate_switch(self.config, active, now=now_dt)
        if not result.get("should_switch"):
            return False
        next_dir = self.next_direction()
        switch_to(self.config, next_dir["id"], str(result["reason"]))
        alert(
            self.config,
            "INFO",
            "direction_switched",
            {"from": active["id"], "to": next_dir["id"], "reason": result},
        )
        return True

    # --- planning -----------------------------------------------------------

    def _in_flight_sim_jobs(self) -> int:
        with connection(self.config) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE job_type IN (?, ?) AND status IN ('QUEUED','RUNNING','WAITING_PLATFORM','RETRY')",
                ("SIMULATE_SINGLE", JOB_SIMULATE_BATCH),
            ).fetchone()
            return int(row["n"] or 0)

    def _active_children(self) -> int:
        """Count child simulations, not queued jobs."""
        return active_simulation_slots(self.config)

    def _pending_evaluations(self) -> int:
        with connection(self.config) as conn:
            rows = conn.execute(
                """
                SELECT a.settings_json FROM alphas a
                WHERE a.status = 'SIMULATED'
                  AND NOT EXISTS (SELECT 1 FROM evaluations e WHERE e.alpha_id = a.id)
                  AND NOT EXISTS (
                      SELECT 1 FROM local_checks lc WHERE lc.alpha_id = a.id
                  )
                """
            ).fetchall()
        if not bool(self.config.get("checks.theme_only", False)):
            return len(rows)
        theme_keys = set()
        for theme in active_themes(self.config):
            region = str(theme.get("region") or "").upper()
            delay = theme.get("delay")
            if region and delay is not None:
                theme_keys.add((region, int(delay)))
        if not theme_keys:
            return 0
        pending = 0
        for row in rows:
            settings = loads(row["settings_json"], {}) or {}
            try:
                key = (
                    str(settings.get("region") or "").upper(),
                    int(settings.get("delay") or 0),
                )
            except (TypeError, ValueError):
                continue
            if key in theme_keys:
                pending += 1
        return pending

    def _batches_today(self) -> int:
        with connection(self.config) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE job_type = ? AND created_at >= ?",
                (JOB_SIMULATE_BATCH, _local_midnight_utc()),
            ).fetchone()
            return int(row["n"] or 0)

    def operator_specs(self):
        if self._operator_specs is None:
            try:
                self._operator_specs = build_specs(PlatformClient.from_config(self.config).get_operators())
            except Exception:  # noqa: BLE001
                self._operator_specs = {}
        return self._operator_specs

    def maybe_schedule_director(self) -> dict[str, Any] | None:
        """Schedule the Strategy Director on a background thread.

        The actual HTTP call still goes through the shared LLM DynamicLimiter
        inside ChatClient, with auxiliary priority, so the Director cannot
        crowd out research agents or bypass 429 backoff.
        """
        if self.dry_run or self.paused() or quota_feedback.hold_active(self.config):
            return None
        if not bool(self.config.get("director.enabled", False)):
            return None
        if not llm_allowed(self.config):
            return None
        if not bool(self.config.get("agents.enabled", True)):
            return None
        quota_state = quota_feedback.build_state(self.config)
        recommendation = str(quota_state.get("recommendation") or "continue")
        state = runtime_control.read_state(self.config)
        last = parse_iso(state.get("updated_at"))
        interval = int(self.config.get("director.interval_seconds", 1800))
        force = state.get("quota_recommendation") != recommendation
        if not force and last is not None:
            if (utc_now() - last).total_seconds() < interval:
                return None
        with self._director_lock:
            if self._director_future is not None and not self._director_future.done():
                return {"scheduled": False, "inflight": True}
            direction = get_active_direction(self.config)
            context = {
                "quota": quota_state,
                "budget": budget.status(self.config),
                "direction": direction,
                "runtime": state,
                "limits": {
                    "batch_concurrency": int(
                        self.config.get("simulation.batch_concurrency", 6)
                    ),
                    "max_concurrency": int(
                        self.config.get("simulation.max_concurrency", 8)
                    ),
                    "daily_budget": budget.daily_limit(self.config),
                },
                "agent_runs": read_agent_states(self.config, live_only=True),
            }
            try:
                self._director_future = self._director_pool.submit(
                    self._run_director, context, recommendation
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not schedule Director: %s", exc)
                return None
        return {"scheduled": True, "recommendation": recommendation}

    def _run_director(
        self,
        context: dict[str, Any],
        recommendation: str,
    ) -> dict[str, Any] | None:
        try:
            result = run_director(
                self.config,
                context,
                timeout=int(self.config.get("director.timeout_seconds", 120)),
            )
            if not result:
                # Keep the last good runtime but record the attempt so the
                # scheduler does not retry every tick.
                runtime_control.write_state(
                    self.config,
                    runtime=runtime_control.runtime(self.config),
                    reason="director_unavailable",
                    updated_at=utc_now_iso(),
                    quota_recommendation=recommendation,
                )
                return None
            raw = result.get("runtime") or {}
            if not isinstance(raw, dict):
                raw = {}
            runtime = {
                "quota_mode": str(raw.get("quota_mode") or "normal"),
                "batch_concurrency_cap": raw.get("batch_concurrency_cap"),
                "research_enabled": bool(raw.get("research_enabled", True)),
                "superalpha_enabled": bool(raw.get("superalpha_enabled", True)),
                "reason": str(raw.get("reason") or result.get("reason") or "")[:300],
            }
            if recommendation in {"hold", "exhausted"}:
                runtime["quota_mode"] = "hold"
                runtime["research_enabled"] = False
                runtime["superalpha_enabled"] = False
            runtime_control.write_state(
                self.config,
                runtime=runtime,
                focus=str(result.get("focus") or "")[:300],
                reason=str(result.get("reason") or runtime.get("reason") or "")[:300],
                updated_at=utc_now_iso(),
                quota_recommendation=recommendation,
            )
            logger.info(
                "Director runtime: quota=%s mode=%s cap=%s research=%s superalpha=%s",
                recommendation,
                runtime["quota_mode"],
                runtime["batch_concurrency_cap"],
                runtime["research_enabled"],
                runtime["superalpha_enabled"],
            )
            return runtime
        except Exception as exc:  # noqa: BLE001
            logger.warning("Director background task failed: %s", exc)
            return None
        finally:
            with self._director_lock:
                self._director_future = None

    def plan_batches(self) -> int:
        if (
            self.dry_run
            or self.paused()
            or quota_feedback.hold_active(self.config)
            or runtime_control.is_hold(self.config)
            or simulation_cooldown(self.config) is not None
        ):
            return 0
        direction = self.ensure_direction()
        if not direction:
            return 0

        max_batches = int(self.config.get("research.daily_batch_limit", 0))
        created = self._batches_today()
        remaining_batches = None if max_batches <= 0 else max(0, max_batches - created)
        if remaining_batches is not None and remaining_batches <= 0:
            return 0

        # Platform limit: 8 concurrent simulation REQUESTS (a multi-simulation
        # with up to 8-10 children is ONE request). Empirically this account
        # accepts 6 requests; keep a margin. Slots are requests, not children.
        max_slots = int(self.config.get("simulation.max_concurrency", 8))
        active_slots = active_simulation_slots(self.config)
        batch_concurrency = int(self.config.get("simulation.batch_concurrency", 6))
        director_cap = runtime_control.batch_concurrency_cap(self.config)
        if director_cap is not None:
            batch_concurrency = max(1, min(batch_concurrency, director_cap))
        free_slots = max(0, max_slots - active_slots)
        if free_slots <= 0:
            logger.info("Platform slots full: %s/%s active", active_slots, max_slots)
            return 0

        max_pending = int(self.config.get("simulation.max_pending_evaluations", 80))
        pending = self._pending_evaluations()
        pending_capacity = max(0, max_pending - pending)
        if pending_capacity <= 0:
            logger.info("Evaluation backlog %s >= %s; pausing new simulations", pending, max_pending)
            return 0
        batch_size = min(
            int(self.config.get("simulation.batch_size", 10)),
            pending_capacity,
        )
        if str((direction or {}).get("region") or "").upper() == "ASI":
            batch_size = min(
                batch_size, int(self.config.get("research.asi_batch_size", 4))
            )
        if batch_size <= 0:
            return 0
        slots = min(free_slots, batch_concurrency)
        if remaining_batches is not None:
            slots = min(slots, remaining_batches)
        if slots <= 0:
            return 0
        enqueued = 0

        # Prefer the research candidate buffer so simulations never starve.
        # Submit at most one batch per tick; the next batch waits until
        # platform children finish.
        self.queue.combine_small_batches(batch_size)
        candidate_batches = claim_batches(self.config, batch_size=batch_size, max_batches=slots)
        specs = self.operator_specs()
        operator_names = set(specs)
        glb_theme_only = bool(
            self.config.get("research.glb_power_pool_only", True)
        )
        asi_theme_only = bool(
            self.config.get("research.asi_power_pool_only", True)
        )
        for batch in candidate_batches:
            settings = loads(batch["settings_json"], {}) or {}
            region = str(settings.get("region") or "").upper()
            items = batch["items"]
            valid_items = []
            for item in items:
                expression = item.get("expression") or ""
                lint = lint_expression(expression)
                arity_errors = validate_arity(expression, specs) if specs else []
                if not lint.ok or arity_errors:
                    mark_candidate_status(self.config, item["id"], "REJECTED")
                    logger.warning(
                        "Rejected candidate %s before simulation: %s %s",
                        item["id"],
                        lint.errors,
                        arity_errors,
                    )
                    continue
                if (glb_theme_only and region == "GLB") or (
                    asi_theme_only and region == "ASI"
                ):
                    from .research.themes import power_pool_shape

                    ok, reason = power_pool_shape(expression, operator_names)
                    if not ok:
                        mark_candidate_status(self.config, item["id"], "REJECTED")
                        logger.info(
                            "Skipping %s candidate %s: not Power Pool shaped (%s)",
                            region,
                            item["id"],
                            reason,
                        )
                        continue
                if region in {"GLB", "ASI"}:
                    from .research.themes import active_theme_datasets

                    theme_datasets = active_theme_datasets(
                        self.config, region=region, delay=int(settings.get("delay") or 1)
                    )
                    dataset = str(item.get("dataset_id") or "")
                    strict = bool(
                        self.config.get(
                            "research.glb_theme_datasets_only"
                            if region == "GLB"
                            else "research.asi_theme_datasets_only",
                            True,
                        )
                    )
                    # GLB always needs a theme match (the platform rejects
                    # otherwise); ASI only when the ASI theme is active.
                    if strict and theme_datasets and dataset not in theme_datasets:
                        mark_candidate_status(self.config, item["id"], "REJECTED")
                        logger.info(
                            "Skipping %s candidate %s: dataset %s is not in the active theme",
                            region,
                            item["id"],
                            dataset or "-",
                        )
                        continue
                    if region == "GLB" and strict and not theme_datasets:
                        mark_candidate_status(self.config, item["id"], "REJECTED")
                        continue

                from .policies.pools import unavailable_fields

                missing = unavailable_fields(expression, region, operator_names)
                if missing:
                    mark_candidate_status(self.config, item["id"], "REJECTED")
                    logger.info(
                        "Skipping %s candidate %s: fields not available in %s (%s)",
                        region,
                        item["id"],
                        region,
                        ", ".join(missing),
                    )
                    continue
                valid_items.append(item)
            if not valid_items:
                continue
            expressions = [item["expression"] for item in valid_items]
            if not budget.can_run(self.config, len(expressions)):
                alert(self.config, "WARNING", "daily_budget_reached", budget.status(self.config))
                break
            is_exploration = any(
                str(item.get("source") or "") in {"template", "field_fallback"}
                or str(item.get("source") or "").startswith("repair:")
                or str(item.get("hypothesis") or "").upper().startswith("EXPLORATION")
                for item in valid_items
            )
            batch_direction_id = valid_items[0].get("direction_id")
            if batch_direction_id is None and not is_exploration:
                batch_direction_id = direction["id"]
            job_id, alphas = submit_batch(
                self.config,
                expressions,
                settings,
                direction_id=batch_direction_id,
                is_exploration=is_exploration,
            )
            if job_id:
                by_expression = {alpha.get("expression"): alpha.get("id") for alpha in alphas}
                for item in valid_items:
                    alpha_id = by_expression.get(item["expression"])
                    if alpha_id:
                        link_candidate_alpha(self.config, item["id"], alpha_id)
                budget.record_simulation(
                    self.config,
                    len(expressions),
                    direction_id=batch_direction_id,
                    is_exploration=is_exploration,
                )
                enqueued += 1
                slots -= 1
                logger.info(
                    "Planned %s from candidate buffer (%s expressions, source=%s)",
                    job_id,
                    len(expressions),
                    valid_items[0].get("source"),
                )
            else:
                for item in valid_items:
                    mark_candidate_status(self.config, item["id"], "DEAD")
        if slots <= 0:
            return enqueued

        for offset in range(slots):
            batch_index = created + enqueued + offset
            # 5 main batches + 1 exploration batch per 6-batch cycle.
            is_exploration = (batch_index % 5 == 4)
            expressions = (
                generate_exploration_expressions(direction, limit=batch_size)
                if is_exploration
                else generate_expressions(direction, limit=batch_size)
            )
            if bool(self.config.get("agents.enabled", False)) and bool(
                self.config.get("agents.plan_expressions", False)
            ):
                agent_context = {
                    "direction": direction,
                    "mode": "exploration" if is_exploration else "main",
                    "max_variants": batch_size,
                    "known_fields": [
                        "assets",
                        "debt_lt",
                        "debt",
                        "cashflow_op",
                        "operating_income",
                        "close",
                        "open",
                        "volume",
                    ],
                    "known_operators": ["ts_zscore", "ts_rank", "rank", "ts_mean", "ts_std_dev"],
                    "seed_expressions": expressions,
                    "constraints": {
                        "region": direction.get("region"),
                        "delay": direction.get("delay"),
                        "universe": direction.get("universe"),
                    },
                }
                agent_expressions = engineer_expressions(self.config, agent_context)
                valid = [expr for expr in agent_expressions if lint_expression(expr).ok]
                if valid:
                    expressions = valid[:batch_size]
                    logger.info("Using %s expressions from wq-engineer", len(expressions))
                else:
                    logger.warning("wq-engineer returned no valid expressions; using templates")
            if not expressions:
                continue
            if not budget.can_run(self.config, len(expressions)):
                alert(self.config, "WARNING", "daily_budget_reached", budget.status(self.config))
                break

            defaults = self.config.simulation_defaults
            region = str(defaults.get("region", "USA"))
            delay = int(defaults.get("delay", 1))
            universe = str(defaults.get("universe", "TOP3000"))
            settings = {
                "region": region,
                "delay": delay,
                "universe": universe,
                "neutralization": _NEUTRALIZATIONS[batch_index % len(_NEUTRALIZATIONS)],
                "decay": _DECAYS[batch_index % len(_DECAYS)],
                "truncation": defaults.get("truncation", 0.08),
                "pasteurization": defaults.get("pasteurization", "ON"),
                "unit_handling": defaults.get("unit_handling", "VERIFY"),
                "nan_handling": defaults.get("nan_handling", "OFF"),
                "language": defaults.get("language", "FASTEXPR"),
                "visualization": defaults.get("visualization", False),
                "test_period": defaults.get("test_period", "P0Y0M"),
                "max_trade": defaults.get("max_trade", "OFF"),
            }
            job_id, alphas = submit_batch(
                self.config,
                expressions,
                settings,
                direction_id=direction["id"],
                is_exploration=is_exploration,
            )
            if job_id:
                budget.record_simulation(
                    self.config,
                    len(expressions),
                    direction_id=direction["id"],
                    is_exploration=is_exploration,
                )
                enqueued += 1
                logger.info(
                    "Planned %s batch %s (%s expressions, exploration=%s)",
                    job_id,
                    batch_index,
                    len(expressions),
                    is_exploration,
                )
        return enqueued

    def plan_research_brief(self) -> int:
        """Once per quota cycle, run the research brief pipeline and submit its best variants."""
        if (
            self.dry_run
            or self.paused()
            or quota_feedback.hold_active(self.config)
            or not runtime_control.research_enabled(self.config)
            or not bool(self.config.get("research.brief_enabled", False))
        ):
            return 0
        max_pending = int(self.config.get("simulation.max_pending_evaluations", 120))
        if self._pending_evaluations() >= max_pending:
            logger.info("Evaluation backlog full; delaying research brief")
            return 0
        interval = int(self.config.get("research.brief_interval_seconds", 3600))
        last_brief = parse_iso(self._state.get("last_brief_at"))
        if last_brief and (utc_now() - last_brief).total_seconds() < interval:
            return 0

        regions = [str(item).upper() for item in (self.config.get("research.brief_regions") or ["USA", "EUR", "GLB"])]
        rows = scan_matrix(
            self.config,
            regions=regions,
            max_pairs=int(self.config.get("research.brief_max_pairs", 3)),
            min_coverage=0.6,
            limit=5,
        )
        if not rows:
            logger.warning("Research brief: no dataset opportunities found")
            self._state["last_brief_at"] = utc_now_iso()
            self._save_state()
            return 0

        used = set(self._state.get("brief_datasets") or [])
        row = next((item for item in rows if item["dataset_id"] not in used), rows[0])
        logger.info(
            "Research brief: %s %s D%s %s (score %.3f)",
            row["dataset_id"],
            row["region"],
            row["delay"],
            row["universe"],
            row["score"],
        )
        result = run_brief(
            self.config,
            dataset_id=row["dataset_id"],
            region=row["region"],
            delay=row["delay"],
            universe=row["universe"],
            query=row["name"],
            max_fields=int(self.config.get("research.brief_max_fields", 20)),
            max_papers=int(self.config.get("research.brief_max_papers", 3)),
            agents=True,
            save=True,
            submit=True,
            max_submit=int(self.config.get("simulation.batch_size", 8)),
            neutralization="INDUSTRY",
        )
        submission = result.get("submission") or {}
        count = int(submission.get("count") or 0)
        if count:
            direction = get_active_direction(self.config)
            budget.record_simulation(
                self.config,
                count,
                direction_id=direction["id"] if direction else None,
                is_exploration=False,
            )
            self._state.setdefault("brief_datasets", [])
            self._state["brief_datasets"].append(row["dataset_id"])
            self._state["brief_datasets"] = self._state["brief_datasets"][-20:]
        self._state["last_brief_at"] = utc_now_iso()
        self._save_state()
        alert(
            self.config,
            "INFO",
            "research_brief",
            {
                "dataset_id": row["dataset_id"],
                "region": row["region"],
                "submission": submission,
            },
        )
        return count

    def _cancel_check_jobs(self, alpha_id: str) -> None:
        with transaction(self.config) as conn:
            conn.execute(
                "UPDATE jobs SET status = 'CANCELLED', finished_at = ? "
                "WHERE job_type = ? AND status IN ('QUEUED','RETRY','WAITING_PLATFORM') "
                "AND payload_json LIKE ?",
                (utc_now_iso(), JOB_CHECK, f"%{alpha_id}%"),
            )

    def _check_pool_signature(self) -> str:
        """Cheap fingerprint of the un-evaluated simulated pool."""
        with connection(self.config) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n, MAX(a.updated_at) AS latest
                FROM alphas a
                WHERE a.status = 'SIMULATED'
                  AND a.platform_alpha_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM evaluations e WHERE e.alpha_id = a.id
                  )
                """
            ).fetchone()
        return f"{int(row['n'] or 0)}:{row['latest'] or ''}"

    def enqueue_checks(self, limit: int = 50) -> dict[str, int]:
        if self.dry_run or self.paused():
            return {"enqueued": 0, "rejected": 0}
        from .evaluation.local_correlation import record_local_check
        # Re-scoring reads every simulation result, so only do it when the pool
        # actually changed or the minimum interval elapsed. Checks themselves
        # take minutes; re-sorting every 30s would usually be a no-op.
        interval = float(self.config.get("checks.enqueue_interval_seconds", 300))
        signature = self._check_pool_signature()
        last_signature = self._state.get("check_pool_signature")
        last_scored = parse_iso(self._state.get("check_pool_scored_at"))
        elapsed = (utc_now() - last_scored).total_seconds() if last_scored else None
        if signature == last_signature and elapsed is not None and elapsed < interval:
            return {"enqueued": 0, "rejected": 0, "skipped": "pool_unchanged"}
        query = """
            SELECT a.id, a.platform_alpha_id, a.settings_json
            FROM alphas a
            WHERE a.status = 'SIMULATED'
              AND a.platform_alpha_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM evaluations e WHERE e.alpha_id = a.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM local_checks lc
                  WHERE lc.alpha_id = a.id
                    AND (
                        lc.passed = 1
                        OR COALESCE(lc.reason, '') NOT IN (
                            'local correlation data unavailable',
                            'local PnL data unavailable'
                        )
                    )
              )
            ORDER BY a.updated_at ASC
            LIMIT ?
        """
        with connection(self.config) as conn:
            # Score the whole un-evaluated pool, not just the oldest slice, so
            # a slow check queue never hides the best factors.
            rows = conn.execute(query, (max(limit * 20, 1000),)).fetchall()

        scored_rows = []
        for row in rows:
            raw = get_latest_simulation_result(self.config, row["id"]) or {}
            is_metrics = raw.get("is") or {}
            pre_score = score_alpha(self.config, is_metrics)
            scored_rows.append((pre_score, row, raw, is_metrics))
        scored_rows.sort(key=lambda item: item[0], reverse=True)

        # The weekly Power Pool theme is the only thing a check can submit
        # into. Checking other regions/delays just wastes the queue and always
        # fails the theme test.
        theme_only = bool(self.config.get("checks.theme_only", False))
        local_corr_prefilter = bool(self.config.get("checks.local_corr_prefilter", False))
        local_corr_cap = int(self.config.get("checks.local_corr_max_per_cycle", 20))
        local_checked = 0
        local_gate_required = bool(
            self.config.get("checks.local_gate_required", True)
        )
        local_pnl_prefilter = bool(self.config.get("checks.local_pnl_prefilter", False))
        local_pnl_cap = int(self.config.get("checks.local_pnl_max_per_cycle", 5))
        local_pnl_checked = 0
        theme_keys: dict[tuple[str, int], dict[str, Any]] = {}
        if theme_only:
            for theme in active_themes(self.config):
                region = str(theme.get("region") or "").upper()
                delay = theme.get("delay")
                if not region or delay is None:
                    continue
                theme_keys[(region, int(delay))] = theme
            if not theme_keys:
                logger.warning(
                    "checks.theme_only is enabled but no theme is active; skipping checks"
                )
                return {"enqueued": 0, "rejected": 0, "skipped": "no_active_theme"}
            filtered = []
            for item in scored_rows:
                _pre_score, row, _raw, is_metrics = item
                settings = loads(row["settings_json"], {}) or {}
                try:
                    key = (
                        str(settings.get("region") or "").upper(),
                        int(settings.get("delay") or 0),
                    )
                except (TypeError, ValueError):
                    continue
                theme = theme_keys.get(key)
                if theme is None:
                    continue
                need_amer = theme.get("requires_amer_sharpe")
                if need_amer is not None and key[0] == "GLB":
                    amer = float(
                        (is_metrics.get("glbAmer") or {}).get("sharpe") or 0.0
                    )
                    if amer <= float(need_amer):
                        continue
                filtered.append(item)
            scored_rows = filtered
            logger.info(
                "Theme filter: %s matching alphas (themes=%s)",
                len(scored_rows),
                ", ".join(f"{r}/D{d}" for r, d in sorted(theme_keys)),
            )

        enqueued = 0
        rejected_hard = 0
        rejected_metric = 0
        prefilter = bool(self.config.get("checks.prefilter_enabled", True))
        min_sharpe = float(self.config.get("checks.prefilter_min_sharpe", 0.8))
        min_fitness = float(self.config.get("checks.prefilter_min_fitness", 0.3))
        for pre_score, row, raw, is_metrics in scored_rows[:limit]:
            alpha_id = row["id"]
            sharpe = float(is_metrics.get("sharpe") or 0.0)
            fitness = float(is_metrics.get("fitness") or 0.0)
            settings = loads(row["settings_json"], {}) or {}
            try:
                region = str(settings.get("region") or "").upper()
                delay = int(settings.get("delay") or 0)
            except (TypeError, ValueError):
                region, delay = "", 0
            theme = theme_keys.get((region, delay)) if theme_only else None
            corr = None

            if prefilter and bool(self.config.get("checks.prefilter_use_is_checks", True)):
                failed_is = [
                    check
                    for check in (is_metrics.get("checks") or [])
                    if str(check.get("result", "")).upper() in {"FAIL", "ERROR"}
                ]
                if failed_is:
                    names = ", ".join(str(check.get("name")) for check in failed_is)
                    quality = score_alpha(self.config, is_metrics)
                    evaluation = {
                        "id": f"EV-ISPREFILTER-{alpha_id}",
                        "alpha_id": alpha_id,
                        "hard_gate": "FAIL",
                        "tier": "C",
                        "quality_score": quality,
                        "sharpe": sharpe,
                        "fitness": fitness,
                        "returns": is_metrics.get("returns"),
                        "turnover": is_metrics.get("turnover"),
                        "drawdown": is_metrics.get("drawdown"),
                        "margin": is_metrics.get("margin"),
                        "checks_summary": {"prefilter": "is_check_failure"},
                        "reason": f"IS prefilter: {names}",
                        "decision": "kill",
                    }
                    save_evaluation(self.config, evaluation)
                    set_alpha_status(
                        self.config,
                        alpha_id,
                        "REJECTED",
                        tier="C",
                        quality_score=quality,
                        decision="kill",
                        decision_reason=evaluation["reason"],
                    )
                    self._cancel_check_jobs(alpha_id)
                    record_local_check(
                        self.config,
                        alpha_id,
                        passed=False,
                        reason=evaluation["reason"],
                    )
                    rejected_hard += 1
                    continue

            if local_gate_required and (
                local_checked >= local_corr_cap
                or local_pnl_checked >= local_pnl_cap
            ):
                # Keep the rest of the batch for the next cycle; the local
                # gate must pass before anything enters the platform queue.
                continue

            if (local_corr_prefilter or local_gate_required) and local_checked < local_corr_cap:
                local_checked += 1
                try:
                    from .evaluation.local_correlation import correlations_for

                    corr = correlations_for(
                        self.config,
                        row["platform_alpha_id"],
                        region=region,
                        allow_fetch=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Local correlation prefilter failed for %s: %s",
                        row["platform_alpha_id"],
                        exc,
                    )
                    corr = None
                if corr is None or not corr.get("candidate"):
                    if local_gate_required:
                        logger.info(
                            "Local gate deferred %s: correlation data unavailable",
                            alpha_id,
                        )
                        record_local_check(
                            self.config,
                            alpha_id,
                            passed=False,
                            reason="local correlation data unavailable",
                        )
                        continue
                if corr:
                    if theme and theme.get("requires_power_pool"):
                        value = corr.get("pp_max")
                        limit_value = float(
                            self.config.get("checks.local_corr_pp_max", 0.5)
                        )
                        label = "local PP correlation"
                    else:
                        value = corr.get("self_max")
                        limit_value = float(
                            self.config.get("checks.local_corr_self_max", 0.7)
                        )
                        label = "local self-correlation"
                    if value is not None and float(value) > limit_value:
                        reason = f"{label} {float(value):.4f} > {limit_value:.2f}"
                        # Only skip the platform check. Keep the alpha in the
                        # SIMULATED pool so it can be checked later or handled
                        # manually; do not mark it REJECTED.
                        self._cancel_check_jobs(alpha_id)
                        record_local_check(
                            self.config,
                            alpha_id,
                            passed=False,
                            reason=reason,
                            sc=corr.get("self_max"),
                            pp=corr.get("pp_max"),
                        )
                        rejected_metric += 1
                        logger.info(
                            "Local correlation prefilter skipped check for %s: %s",
                            alpha_id,
                            reason,
                        )
                        continue

            if (local_pnl_prefilter or local_gate_required) and local_pnl_checked < local_pnl_cap:
                local_pnl_checked += 1
                try:
                    from .evaluation.local_correlation import quality_for

                    pnl_quality = quality_for(
                        self.config,
                        row["platform_alpha_id"],
                        allow_fetch=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Local PnL quality prefilter failed for %s: %s",
                        row["platform_alpha_id"],
                        exc,
                    )
                    pnl_quality = None
                if pnl_quality is None:
                    if local_gate_required:
                        logger.info(
                            "Local gate deferred %s: PnL data unavailable",
                            alpha_id,
                        )
                        record_local_check(
                            self.config,
                            alpha_id,
                            passed=False,
                            reason="local PnL data unavailable",
                        )
                        continue
                if pnl_quality and pnl_quality.get("spike"):
                    reason = f"spike PnL: {pnl_quality.get('reason')}"
                    # Skip only the platform check; keep the alpha SIMULATED
                    # for a later manual or automatic review.
                    self._cancel_check_jobs(alpha_id)
                    record_local_check(
                        self.config,
                        alpha_id,
                        passed=False,
                        reason=reason,
                        sc=(corr or {}).get("self_max"),
                        pp=(corr or {}).get("pp_max"),
                        pnl_spike=True,
                    )
                    rejected_metric += 1
                    logger.info(
                        "Local PnL prefilter skipped check for %s: %s",
                        alpha_id,
                        reason,
                    )
                    continue

            if local_gate_required:
                record_local_check(
                    self.config,
                    alpha_id,
                    passed=True,
                    reason="local PnL + SC pass",
                    sc=(corr or {}).get("self_max"),
                    pp=(corr or {}).get("pp_max"),
                    pnl_spike=False,
                )

            metric_gate = bool(
                self.config.get("checks.prefilter_metric_gate", False)
            )
            if prefilter and metric_gate and (sharpe < min_sharpe or fitness < min_fitness):
                quality = score_alpha(self.config, is_metrics)
                evaluation = {
                    "id": f"EV-PREFILTER-{alpha_id}",
                    "alpha_id": alpha_id,
                    "hard_gate": "FAIL",
                    "tier": "C",
                    "quality_score": quality,
                    "sharpe": sharpe,
                    "fitness": fitness,
                    "returns": is_metrics.get("returns"),
                    "turnover": is_metrics.get("turnover"),
                    "drawdown": is_metrics.get("drawdown"),
                    "margin": is_metrics.get("margin"),
                    "checks_summary": {"prefilter": "low_sharpe_or_fitness"},
                    "reason": f"prefilter: sharpe {sharpe:.2f} < {min_sharpe} or fitness {fitness:.2f} < {min_fitness}",
                    "decision": "kill",
                }
                save_evaluation(self.config, evaluation)
                set_alpha_status(
                    self.config,
                    alpha_id,
                    "REJECTED",
                    tier="C",
                    quality_score=quality,
                    decision="kill",
                    decision_reason=evaluation["reason"],
                )
                self._cancel_check_jobs(alpha_id)
                rejected_metric += 1
                continue
            with connection(self.config) as conn:
                active = conn.execute(
                    "SELECT 1 FROM jobs WHERE job_type = ? "
                    "AND status IN ('QUEUED','RUNNING','WAITING_PLATFORM','RETRY') "
                    "AND payload_json LIKE ? LIMIT 1",
                    (JOB_CHECK, f"%{alpha_id}%"),
                ).fetchone()
            if active:
                continue
            self.queue.enqueue(
                JOB_CHECK,
                {"alpha_id": alpha_id, "platform_alpha_id": row["platform_alpha_id"]},
                priority=max(1, min(100, int(round(100 - pre_score * 95)))),
            )
            enqueued += 1
        rejected = rejected_hard + rejected_metric
        if rejected:
            logger.info(
                "Prefilter rejected %s alphas (%s hard IS fail, %s metric gate)",
                rejected,
                rejected_hard,
                rejected_metric,
            )
        self._state["check_pool_signature"] = self._check_pool_signature()
        self._state["check_pool_scored_at"] = utc_now_iso()
        return {
            "enqueued": enqueued,
            "rejected": rejected,
            "rejected_hard": rejected_hard,
            "rejected_metric": rejected_metric,
        }

    def submit_due(self) -> int:
        if self.dry_run or self.paused():
            return 0
        if not submission.cutoff_reached(self.config):
            return 0
        counts = submission.daily_counts(self.config)
        daily_max = int(self.config.get("submission.daily_max", 4))
        remaining = max(0, daily_max - counts["total"])
        if remaining <= 0:
            return 0

        candidates = submission.select_candidates(self.config, limit=remaining)
        if (
            not candidates
            and counts["total"] == 0
            and bool(self.config.get("submission.family_fallback_when_empty", True))
        ):
            # Nothing diverse is left: still try the best same-family Alpha so
            # the day does not end without a submission attempt.
            candidates = submission.select_candidates(
                self.config, limit=remaining, strict_family=False
            )
            if candidates:
                logger.info(
                    "No diverse submission candidate; falling back to same-family pool"
                )
        if not candidates:
            if counts["total"] < int(self.config.get("submission.daily_min", 1)):
                alert(self.config, "WARNING", "no_submittable_candidate", submission.status(self.config))
            return 0

        enqueued = 0
        for candidate in candidates:
            tier = candidate.get("tier")
            allowed, reason = submission.can_submit(self.config, tier)
            if not allowed:
                logger.info("Skipping submission %s: %s", candidate["local_alpha_id"], reason)
                continue
            self.queue.enqueue(
                JOB_SUBMIT,
                {
                    "alpha_id": candidate["local_alpha_id"],
                    "platform_alpha_id": candidate["platform_alpha_id"],
                    "tier": tier,
                    "dry_run": bool(self.config.get("submission.dry_run", True)),
                },
                idempotency_key=f"submit:{candidate['local_alpha_id']}:{date_local()}",
            )
            enqueued += 1
        if enqueued:
            logger.info("Enqueued %s submission jobs", enqueued)
        return enqueued

    def maybe_generate_reports(self) -> list[str]:
        """Generate a cycle report after each quota reset."""
        if not bool(self.config.get("scheduler.generate_reports", True)):
            return []
        now = local_now()
        completed_end = quota.completed_cycle_end(self.config, utc_now())
        if utc_now() < completed_end:
            return []
        cycle_key = quota.completed_cycle_key(self.config, utc_now())
        today = now.strftime("%Y-%m-%d")
        generated: list[str] = []
        if self._state.get("last_report_cycle") != cycle_key:
            path = generate_cycle_report(self.config)
            generated.append(str(path))
            direction = get_active_direction(self.config)
            if direction:
                generated.append(str(generate_direction_report(self.config, direction["id"])))
            self._state["last_report_cycle"] = cycle_key
            if bool(self.config.get("agents.enabled", False)) and bool(
                self.config.get("agents.auto_curate", False)
            ):
                try:
                    counts = curate_daily(self.config, today)
                    generated.append(f"curator:{counts}")
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Curator failed")
                    alert(self.config, "ERROR", "curator_failed", str(exc))
            alert(self.config, "INFO", "reports_generated", generated)

        # Weekly on Sunday, monthly on the first day of the month.
        if now.weekday() == 6 and self._state.get("last_weekly_report") != today:
            generated.append(str(generate_weekly_report(self.config, today)))
            self._state["last_weekly_report"] = today
        if now.day == 1 and self._state.get("last_monthly_report") != today:
            generated.append(str(generate_monthly_report(self.config, today[:7])))
            self._state["last_monthly_report"] = today
        return generated

    # --- tick ---------------------------------------------------------------

    def maybe_maintain_osmosis(self) -> dict[str, Any] | None:
        """Weekly Osmosis repair on a background thread.

        The platform snapshots the allocation on Sunday 23:59 EST, so the job
        runs on the configured weekday morning (local time) and is idempotent:
        a valid configuration is left untouched.
        """
        if not bool(self.config.get("osmosis.enabled", True)):
            return None
        if self.dry_run or self.paused():
            return None
        now = local_now()
        weekday = int(self.config.get("osmosis.weekday", 6))
        run_after = str(self.config.get("osmosis.run_after", "08:00"))
        try:
            hour, minute = [int(part) for part in run_after.split(":", 1)]
        except ValueError:
            hour, minute = 8, 0
        if now.weekday() != weekday or (now.hour, now.minute) < (hour, minute):
            return None
        today = now.strftime("%Y-%m-%d")
        if self._state.get("last_osmosis_run") == today:
            return None
        retry_after = parse_iso(self._state.get("osmosis_retry_after"))
        if retry_after is not None and utc_now() < retry_after:
            return None
        with self._osmosis_lock:
            if self._osmosis_future is not None and not self._osmosis_future.done():
                return {"scheduled": False, "inflight": True}
            self._state["last_osmosis_run"] = today
            self._state["osmosis_attempts"] = 0
            self._state["osmosis_retry_after"] = None
            self._save_state()
            try:
                self._osmosis_future = self._osmosis_pool.submit(self._run_osmosis)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not schedule Osmosis maintenance: %s", exc)
                return None
        return {"scheduled": True}

    def _run_osmosis(self) -> dict[str, Any] | None:
        auto_apply = bool(self.config.get("osmosis.auto_apply", True))
        try:
            result = osmosis.maintain(self.config, dry_run=not auto_apply)
            logger.info("Osmosis maintenance: %s", result)
            if result.get("problems"):
                # The plan could not be validated: retry later today, a
                # transient platform hiccup may be the cause.
                self._schedule_osmosis_retry()
            return result
        except Exception as exc:  # noqa: BLE001
            logger.exception("Osmosis maintenance failed")
            alert(self.config, "ERROR", "osmosis_failed", str(exc)[:500])
            self._schedule_osmosis_retry()
            return {"error": str(exc)[:500]}

    def _schedule_osmosis_retry(self) -> None:
        """Allow a couple of retries per Sunday instead of skipping a week."""
        with self._osmosis_lock:
            attempts = int(self._state.get("osmosis_attempts") or 0) + 1
            self._state["osmosis_attempts"] = attempts
            self._state["last_osmosis_run"] = None
            if attempts >= int(self.config.get("osmosis.max_attempts", 3)):
                # Give up for this week; the weekly report keeps the failure.
                self._state["last_osmosis_run"] = local_now().strftime("%Y-%m-%d")
                self._state["osmosis_retry_after"] = None
            else:
                retry_at = utc_now().replace(microsecond=0) + timedelta(
                    minutes=int(self.config.get("osmosis.retry_minutes", 45))
                )
                self._state["osmosis_retry_after"] = retry_at.isoformat(timespec="seconds")
            self._save_state()

    def tick(self) -> dict[str, Any]:
        if bool(self.config.get("quota.feedback_enabled", True)):
            quota_feedback.sync(self.config)
        if self.paused():
            logger.info("Scheduler paused; skipping tick")
            return {"paused": True}
        director_runtime = self.maybe_schedule_director()
        direction = self.ensure_direction()
        switched = self.check_switch()
        reconcile_stale(self.config, int(self.config.get("research.candidate_requeue_minutes", 60)))
        reconcile_failed_simulations(self.config, int(self.config.get("research.simulation_failure_minutes", 30)))
        last_idea_link = parse_iso(self._state.get("last_idea_link_at"))
        if last_idea_link is None or (utc_now() - last_idea_link).total_seconds() > 300:
            try:
                link_ideas(self.config)
            except Exception:  # noqa: BLE001
                logger.exception("Idea linking failed")
            self._state["last_idea_link_at"] = utc_now_iso()
        brief_count = self.plan_research_brief()
        planned = self.plan_batches()
        checks = self.enqueue_checks()
        submissions = self.submit_due()
        reports = self.maybe_generate_reports()
        osmosis_run = self.maybe_maintain_osmosis()
        self._state["last_tick_at"] = utc_now_iso()
        self._save_state()
        return {
            "paused": False,
            "quota_hold": quota_feedback.hold_active(self.config),
            "director_runtime": director_runtime,
            "direction": direction["id"] if direction else None,
            "switched": switched,
            "research_brief_alphas": brief_count,
            "planned_batches": planned,
            "enqueued_checks": checks["enqueued"],
            "prefiltered": checks["rejected"],
            "enqueued_submissions": submissions,
            "reports": reports,
            "osmosis": osmosis_run,
            "dry_run": self.dry_run,
        }

    def run_once(self) -> dict[str, Any]:
        return self.tick()

    def _local_corr_loop(self) -> None:
        """Refresh the OS PnL cache and prefetch candidate PnLs off-tick."""
        from .evaluation.local_correlation import prefetch_candidates, refresh

        self._stop.wait(30)
        while not self._stop.is_set():
            try:
                refresh(self.config)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Local correlation cache refresh failed: %s", exc)
            try:
                prefetch = int(self.config.get("checks.local_corr_prefetch", 10))
                ids = self._local_corr_candidate_ids(limit=prefetch)
                if ids:
                    added = prefetch_candidates(self.config, ids, limit=prefetch)
                    if added:
                        logger.info(
                            "Local correlation prefetched %s candidate PnLs", added
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Local correlation candidate prefetch failed: %s", exc)
            self._stop.wait(1800)

    def _local_corr_candidate_ids(self, limit: int = 10) -> list[str]:
        theme_only = bool(self.config.get("checks.theme_only", False))
        theme_keys: set[tuple[str, int]] = set()
        if theme_only:
            for theme in active_themes(self.config):
                region = str(theme.get("region") or "").upper()
                delay = theme.get("delay")
                if region and delay is not None:
                    theme_keys.add((region, int(delay)))
            if not theme_keys:
                return []
        ids: list[str] = []
        with connection(self.config) as conn:
            rows = conn.execute(
                """
                SELECT platform_alpha_id, settings_json FROM alphas
                WHERE status = 'SIMULATED'
                  AND platform_alpha_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM evaluations e WHERE e.alpha_id = alphas.id
                  )
                ORDER BY updated_at DESC
                LIMIT 500
                """
            ).fetchall()
        for row in rows:
            if theme_only:
                settings = loads(row["settings_json"], {}) or {}
                try:
                    key = (
                        str(settings.get("region") or "").upper(),
                        int(settings.get("delay") or 0),
                    )
                except (TypeError, ValueError):
                    continue
                if key not in theme_keys:
                    continue
            ids.append(str(row["platform_alpha_id"]))
            if len(ids) >= limit:
                break
        return ids

    def run_forever(self, with_workers: bool = True) -> None:
        lock_path = self.config.data_dir / "wq.lock"
        if lock_path.exists():
            try:
                existing_pid = int(lock_path.read_text(encoding="utf-8").strip())
                os.kill(existing_pid, 0)
            except (ValueError, OSError):
                existing_pid = None
            if existing_pid:
                logger.error("Another wq run instance is already running (pid %s)", existing_pid)
                return
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        lock_path.write_text(str(os.getpid()), encoding="utf-8")

        def _handle_signal(signum, frame):  # noqa: ARG001
            logger.info("Received signal %s; stopping scheduler", signum)
            self.stop()

        try:
            signal.signal(signal.SIGTERM, _handle_signal)
            signal.signal(signal.SIGINT, _handle_signal)
        except ValueError:
            pass

        # Single-instance daemon: any RUNNING row belongs to a dead process.
        self.queue.recover_stale(stale_after_seconds=0.0)
        split = self.queue.split_oversized_batches(
            int(self.config.get("simulation.batch_size", 2))
        )
        if split:
            logger.info("Split %s oversized queued batches to fit slot budget", split)
        merged = self.queue.combine_small_batches(
            int(self.config.get("simulation.batch_size", 2))
        )
        if merged:
            logger.info("Merged queued singles into %s multi-simulation requests", merged)
        removed = cleanup_agent_states(self.config)
        if removed:
            logger.info("Removed %s orphan agent heartbeat files", removed)
        recompute_direction_stats(self.config)

        threads: list[threading.Thread] = []
        if bool(self.config.get("checks.local_corr_prefilter", False)):
            local_corr_thread = threading.Thread(
                target=self._local_corr_loop,
                name="wq-local-corr",
                daemon=True,
            )
            local_corr_thread.start()
            threads.append(local_corr_thread)
        if with_workers:
            controller = None
            if bool(self.config.get("agents.dynamic_concurrency.enabled", True)):
                from .agents.concurrency import ConcurrencyController

                controller = ConcurrencyController(self.config)
                controller_thread = threading.Thread(
                    target=controller.run_forever,
                    name="wq-concurrency",
                    daemon=True,
                )
                controller_thread.start()
                threads.append(controller_thread)
            workers = [
                ("research-a", ResearchWorker(self.config, worker_name="research-a")),
                ("sim", SimWorker(self.config, concurrency=int(self.config.get("simulation.worker_threads", 6)))),
                ("check", CheckWorker(self.config, concurrency=int(self.config.get("checks.concurrency", 3)))),
                ("submit", SubmitWorker(self.config)),
            ]
            if int(self.config.get("research.parallel_workers", 1)) >= 2:
                workers.append(
                    (
                        "research-b",
                        ResearchWorker(self.config, worker_name="research-b"),
                    )
                )
            if bool(self.config.get("superalpha.enabled", True)):
                workers.append(("superalpha", SuperAlphaWorker(self.config)))
            if bool(self.config.get("spc.enabled", False)):
                workers.append(("spc", SPCWorker(self.config)))
            self._workers = [worker for _, worker in workers]
            if controller is not None:
                self._workers.append(controller)
            for name, worker in workers:
                thread = threading.Thread(target=worker.run_forever, name=f"wq-{name}", daemon=True)
                thread.start()
                threads.append(thread)
            logger.info("Started %s worker threads", len(threads))

        tick_seconds = int(self.config.get("scheduler.tick_seconds", 30))
        logger.info("Scheduler started (dry_run=%s, tick=%ss)", self.dry_run, tick_seconds)
        while not self._stop.is_set():
            try:
                result = self.tick()
                logger.info("Scheduler tick: %s", result)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Scheduler tick failed")
                alert(self.config, "ERROR", "scheduler_tick_failed", str(exc))
            self._stop.wait(tick_seconds)
        self.stop()
        for thread in threads:
            thread.join(timeout=10)
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        logger.info("Scheduler stopped")

    def status(self) -> dict[str, Any]:
        direction = get_active_direction(self.config)
        return {
            "paused": self.paused(),
            "quota_hold": quota_feedback.hold_active(self.config),
            "quota_state": quota_feedback.build_state(self.config),
            "dry_run": self.dry_run,
            "active_direction": direction,
            "budget": budget.status(self.config),
            "submission": submission.status(self.config),
            "in_flight_sim_jobs": self._in_flight_sim_jobs(),
            "batches_today": self._batches_today(),
        }
