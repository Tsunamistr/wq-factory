"""Continuous research producer: papers/docs/datasets -> candidate buffer."""

from __future__ import annotations

import threading
import time
from typing import Any

from ..config import Config
from ..db.candidates import add_candidates, count_new
from ..db.leases import acquire_lease, recently_researched, release_lease
from ..expressions.templates import generate_expressions
from ..logging import get_logger
from ..notifications import alert
from ..platform.settings import merge_settings
from ..research.brief import run_brief
from ..research.feedback import dataset_feedback
from ..research.matrix import scan as scan_matrix
from ..research.repair import run_repair
from ..utils.time import utc_now_iso

logger = get_logger("jobs.research_worker")


class ResearchWorker:
    def __init__(
        self,
        config: Config,
        *,
        worker_name: str = "research-a",
        role: str = "main",
    ):
        self.config = config
        self.worker_name = worker_name
        self.role = role
        self._stop = threading.Event()
        self._used_datasets: set[str] = set()
        self.low_watermark = int(config.get("research.candidate_low_watermark", 40))
        self.high_watermark = int(config.get("research.candidate_high_watermark", 160))
        self.interval = int(config.get("research.producer_interval_seconds", 300))
        self._last_explorer_at = 0.0
        self._explorer_state = config.data_dir / "last_explorer_at"
        self._last_repair_at = 0.0
        self._repair_state = config.data_dir / "last_repair_at"
        self._cycles = 0
        self._exploration_index = 0
        self._exploration_regions = [
            str(item).upper()
            for item in (config.get("research.exploration_regions") or ["EUR", "GLB", "ASI"])
        ]
        self._exploration_every = int(
            config.get("research.exploration_every_n_cycles", 5)
        )

    def _explorer_due(self) -> bool:
        if not bool(self.config.get("research.explorer_enabled", True)):
            return False
        interval = float(self.config.get("research.explorer_interval_seconds", 21600))
        now = time.time()
        last = self._last_explorer_at
        try:
            last = max(last, float(self._explorer_state.read_text().strip()))
        except (OSError, ValueError):
            pass
        if now - last >= interval:
            self._last_explorer_at = now
            try:
                self._explorer_state.write_text(str(now))
            except OSError:
                pass
            return True
        return False

    def _repair_due(self) -> bool:
        if not bool(self.config.get("research.repair_enabled", True)):
            return False
        interval = float(self.config.get("research.repair_interval_seconds", 1800))
        now = time.time()
        last = self._last_repair_at
        try:
            last = max(last, float(self._repair_state.read_text().strip()))
        except (OSError, ValueError):
            pass
        if now - last >= interval:
            self._last_repair_at = now
            try:
                self._repair_state.write_text(str(now))
            except OSError:
                pass
            return True
        return False

    def paused(self) -> bool:
        return (self.config.data_dir / "PAUSED").exists()

    def stop(self) -> None:
        self._stop.set()

    def seed_templates(self, direction: dict[str, Any] | None) -> int:
        expressions = generate_expressions(direction, limit=20)
        if not expressions:
            return 0
        defaults = self.config.simulation_defaults
        region = (direction or {}).get("region") or defaults.get("region", "USA")
        delay = (direction or {}).get("delay") or defaults.get("delay", 1)
        universe = (direction or {}).get("universe") or defaults.get("universe", "TOP3000")
        items = []
        # A small safety buffer only; the research producer is the main source.
        for neutralization in ("NONE", "INDUSTRY", "SLOW_AND_FAST"):
            for decay in (0, 4):
                for expression in expressions:
                    items.append(
                        {
                            "expression": expression,
                            "settings": {
                                "region": region,
                                "delay": delay,
                                "universe": universe,
                                "neutralization": neutralization,
                                "decay": decay,
                                "truncation": defaults.get("truncation", 0.08),
                                "pasteurization": defaults.get("pasteurization", "ON"),
                                "unit_handling": defaults.get("unit_handling", "VERIFY"),
                                "nan_handling": defaults.get("nan_handling", "OFF"),
                                "language": defaults.get("language", "FASTEXPR"),
                                "visualization": defaults.get("visualization", False),
                                "test_period": defaults.get("test_period", "P0Y0M"),
                                "max_trade": defaults.get("max_trade", "OFF"),
                            },
                        }
                    )
        return add_candidates(
            self.config,
            items,
            source="template",
            direction_id=(direction or {}).get("id"),
            region=region,
            delay=delay,
            universe=universe,
            priority=300,
        )

    def _fallback_from_fields(
        self,
        row: dict[str, Any],
        result: dict[str, Any],
        direction: dict[str, Any] | None,
    ) -> int:
        context = result.get("context") or {}
        fields = context.get("fields") or []
        if not fields:
            return 0
        defaults = self.config.simulation_defaults
        settings = merge_settings(
            self.config,
            {
                "region": row["region"],
                "delay": row["delay"],
                "universe": row["universe"],
                "neutralization": str(self.config.get("research.brief_neutralization", "SLOW_AND_FAST")),
                "decay": 0,
                "truncation": defaults.get("truncation", 0.08),
            },
        )
        items = []
        for field in fields[:5]:
            field_id = field.get("id")
            if not field_id:
                continue
            for expression in (
                f"rank(ts_zscore({field_id}, 20))",
                f"rank({field_id})",
                f"group_rank(ts_zscore({field_id}, 60), sector)",
            ):
                items.append({"expression": expression, "settings": settings, "hypothesis": field.get("description")})
        return add_candidates(
            self.config,
            items,
            source="field_fallback",
            direction_id=(direction or {}).get("id"),
            dataset_id=row["dataset_id"],
            dataset_ids=[row["dataset_id"]],
            region=row["region"],
            delay=row["delay"],
            universe=row["universe"],
            priority=120,
        )

    def _fallback_templates(self, direction: dict[str, Any] | None) -> int:
        expressions = generate_expressions(direction, limit=8)
        if not expressions:
            return 0
        defaults = self.config.simulation_defaults
        items = [
            {
                "expression": expression,
                "settings": {
                    "region": (direction or {}).get("region") or defaults.get("region", "USA"),
                    "delay": (direction or {}).get("delay") or defaults.get("delay", 1),
                    "universe": (direction or {}).get("universe") or defaults.get("universe", "TOP3000"),
                    "neutralization": "NONE",
                    "decay": 0,
                    "truncation": defaults.get("truncation", 0.08),
                    "pasteurization": defaults.get("pasteurization", "ON"),
                    "unit_handling": defaults.get("unit_handling", "VERIFY"),
                    "nan_handling": defaults.get("nan_handling", "OFF"),
                    "language": defaults.get("language", "FASTEXPR"),
                    "visualization": defaults.get("visualization", False),
                    "test_period": defaults.get("test_period", "P0Y0M"),
                    "max_trade": defaults.get("max_trade", "OFF"),
                },
            }
            for expression in expressions
        ]
        added = add_candidates(
            self.config,
            items,
            source="template",
            direction_id=(direction or {}).get("id"),
            region=(direction or {}).get("region"),
            delay=(direction or {}).get("delay"),
            universe=(direction or {}).get("universe"),
            priority=300,
        )
        return added

    def run_once(self, direction: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.paused():
            return {"paused": True, "added": 0}
        current = count_new(self.config)
        if current == 0:
            seeded = self.seed_templates(direction)
            if seeded:
                logger.info("Seeded %s template candidates", seeded)
            current = count_new(self.config)
        if self.role == "main" and self._repair_due() and current < self.high_watermark:
            repaired = run_repair(
                self.config,
                limit=int(self.config.get("research.repair_limit", 5)),
            )
            if repaired:
                logger.info("Repair producer added %s candidates", repaired)
                current = count_new(self.config)
        if current >= self.high_watermark:
            return {"skipped": "buffer_full", "new": current, "added": 0}

        self._cycles += 1
        forced_region: str | None = None
        if self.role == "explorer" and self._exploration_regions:
            # Dedicated exploration worker: every cycle targets a non-active
            # region in rotation. The main worker no longer forces exploration
            # cycles, so the two workers do not duplicate each other.
            forced_region = self._exploration_regions[
                self._exploration_index % len(self._exploration_regions)
            ]
            self._exploration_index += 1
            logger.info(
                "Explorer worker %s: region %s", self.worker_name, forced_region
            )

        if forced_region:
            regions = [forced_region]
        else:
            regions = [str(item).upper() for item in (self.config.get("research.brief_regions") or ["USA", "EUR", "GLB"])]
        allowlist = {str(item) for item in (self.config.get("research.dataset_allowlist") or [])}
        rows = scan_matrix(
            self.config,
            regions=regions,
            max_pairs=int(self.config.get("research.brief_max_pairs", 3)),
            min_coverage=0.6,
            limit=max(8, len(allowlist) * 6) if allowlist else 8,
        )
        if allowlist:
            rows = [row for row in rows if str(row.get("dataset_id")) in allowlist]
        if forced_region:
            region_rows = [
                row for row in rows
                if str(row.get("region") or "").upper() == forced_region
            ]
            if region_rows:
                rows = region_rows
            else:
                logger.info(
                    "No %s datasets available; falling back to the normal region mix",
                    forced_region,
                )
                forced_region = None
        scored_rows = []
        for row in rows:
            feedback = dataset_feedback(self.config, row["dataset_id"])
            metrics = feedback.get("metrics") or {}
            evaluated = int(metrics.get("evaluated") or 0)
            avg_sharpe = float(metrics.get("avg_sharpe") or 0.0)
            avg_turnover = float(metrics.get("avg_turnover") or 0.0)
            max_sharpe = float(metrics.get("max_sharpe") or 0.0)
            max_fitness = float(metrics.get("max_fitness") or 0.0)
            min_best_sharpe = float(self.config.get("research.gating_min_best_sharpe", 1.0))
            min_best_fitness = float(self.config.get("research.gating_min_best_fitness", 0.8))
            min_evaluated = int(self.config.get("research.gating_min_evaluated", 10))
            promising = max_sharpe >= min_best_sharpe or max_fitness >= min_best_fitness
            if (
                str(row["dataset_id"]) not in allowlist
                and evaluated >= min_evaluated
                and not promising
                and (avg_sharpe < 0.2 or avg_turnover > 0.8)
            ):
                logger.info(
                    "Skipping dataset %s: evaluated=%s avg_sharpe=%.2f max_sharpe=%.2f max_fitness=%.2f",
                    row["dataset_id"],
                    evaluated,
                    avg_sharpe,
                    max_sharpe,
                    max_fitness,
                )
                continue
            row = dict(row)
            row["_feedback_score"] = avg_sharpe
            scored_rows.append(row)
        scored_rows.sort(key=lambda item: item.get("score", 0) + 0.1 * item.get("_feedback_score", 0), reverse=True)
        candidates = [row for row in scored_rows if row["dataset_id"] not in self._used_datasets]
        if not candidates:
            candidates = scored_rows
            self._used_datasets.clear()
        if not candidates:
            added = self._fallback_templates(direction)
            return {"added": added, "source": "template", "reason": "no_matrix_rows"}

        cooldown = int(self.config.get("research.dataset_cooldown_minutes", 120))
        lease_ttl = int(self.config.get("research.lease_ttl_seconds", 1800))
        row = None
        for candidate in candidates:
            if cooldown > 0 and recently_researched(
                self.config,
                str(candidate["dataset_id"]),
                str(candidate["region"]),
                cooldown,
            ):
                logger.info(
                    "Skipping %s/%s: researched within %s minutes",
                    candidate["dataset_id"],
                    candidate["region"],
                    cooldown,
                )
                continue
            if not acquire_lease(
                self.config,
                self.worker_name,
                str(candidate["dataset_id"]),
                str(candidate["region"]),
                candidate.get("delay"),
                candidate.get("universe"),
                ttl_seconds=lease_ttl,
            ):
                logger.info(
                    "Skipping %s/%s: leased by another researcher",
                    candidate["dataset_id"],
                    candidate["region"],
                )
                continue
            row = candidate
            break
        if row is None:
            return {"skipped": "all_leased", "added": 0}

        lease_key = (
            str(row["dataset_id"]),
            str(row["region"]),
            row.get("delay"),
            row.get("universe"),
        )
        self._used_datasets.add(row["dataset_id"])
        dataset_ids = [row["dataset_id"]]
        if bool(self.config.get("research.multi_dataset_enabled", True)):
            secondary = next(
                (item for item in candidates[1:] if item["dataset_id"] != row["dataset_id"]),
                None,
            )
            if secondary:
                dataset_ids.append(secondary["dataset_id"])
        try:
            result = run_brief(
                self.config,
                dataset_id=row["dataset_id"],
                dataset_ids=dataset_ids,
                region=row["region"],
                delay=row["delay"],
                universe=row["universe"],
                query=" ".join(part for part in (row.get("name"), row.get("category"), row.get("subcategory")) if part),
                max_fields=int(self.config.get("research.brief_max_fields", 20)),
                max_papers=int(self.config.get("research.brief_max_papers", 3)),
                agents=True,
                explore=self.role == "main" and self._explorer_due(),
                save=True,
                submit=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Research brief failed")
            alert(self.config, "ERROR", "research_brief_failed", str(exc))
            result = {}

        engineer = result.get("engineer") or {}
        variants = engineer.get("variants") or []
        items: list[dict[str, Any]] = []
        defaults = self.config.simulation_defaults
        for variant in variants:
            expression = variant.get("expression")
            if not expression:
                continue
            overrides = variant.get("settings_overrides") or {}
            settings = merge_settings(
                self.config,
                {
                    "region": row["region"],
                    "delay": row["delay"],
                    "universe": row["universe"],
                    "neutralization": str(self.config.get("research.brief_neutralization", "SLOW_AND_FAST")),
                    "decay": 0,
                    "truncation": defaults.get("truncation", 0.08),
                    **overrides,
                },
            )
            hypothesis = variant.get("rationale")
            if forced_region or self.role == "explorer":
                tag = forced_region or str(row.get("region") or "")
                hypothesis = f"EXPLORATION REGION {tag}: {hypothesis or ''}"
            items.append(
                {
                    "expression": expression,
                    "settings": settings,
                    "hypothesis": hypothesis,
                    "priority": variant.get("priority", 50),
                }
            )

        exploration_ids = [
            str(item)
            for item in (result.get("context") or {}).get("exploration_dataset_ids") or []
        ]
        candidate_dataset_ids = list(dict.fromkeys(list(dataset_ids) + exploration_ids))
        candidate_direction_id = (direction or {}).get("id")
        if forced_region or self.role == "explorer":
            # Exploration cycles are not attributed to the active direction.
            candidate_direction_id = None
        added = add_candidates(
            self.config,
            items,
            source="brief",
            direction_id=candidate_direction_id,
            dataset_id=row["dataset_id"],
            dataset_ids=candidate_dataset_ids,
            region=row["region"],
            delay=row["delay"],
            universe=row["universe"],
            priority=50,
        )
        if added == 0:
            added = self._fallback_from_fields(row, result, direction)
        if added == 0:
            added = self._fallback_templates(direction)
        logger.info(
            "Research producer %s: %s %s D%s %s -> %s candidates",
            self.worker_name,
            row["dataset_id"],
            row["region"],
            row["delay"],
            row["universe"],
            added,
        )
        release_lease(self.config, self.worker_name, *lease_key)
        return {
            "added": added,
            "dataset_id": row["dataset_id"],
            "region": row["region"],
            "delay": row["delay"],
            "universe": row["universe"],
            "variants": len(variants),
            "new_buffer": count_new(self.config),
        }

    def run_forever(self) -> None:
        logger.info(
            "Research producer %s started (role=%s)", self.worker_name, self.role
        )
        if self.role == "main":
            try:
                if count_new(self.config) == 0:
                    seeded = self.seed_templates(None)
                    logger.info("Research producer seeded %s template candidates", seeded)
            except Exception:  # noqa: BLE001
                logger.exception("Template seeding failed")
        else:
            # Stagger the explorer so both workers do not hit the LLM at once.
            self._stop.wait(
                float(self.config.get("research.explorer_start_delay_seconds", 45))
            )
        while not self._stop.is_set():
            started = time.time()
            try:
                result = self.run_once()
                logger.info("Research producer %s result: %s", self.worker_name, result)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Research producer %s failed", self.worker_name)
                alert(self.config, "ERROR", "research_producer_failed", str(exc))
            # Keep researching continuously: only wait for the part of the
            # interval that the cycle did not already consume.
            elapsed = time.time() - started
            self._stop.wait(max(0.0, self.interval - elapsed))
        logger.info("Research producer %s stopped", self.worker_name)
