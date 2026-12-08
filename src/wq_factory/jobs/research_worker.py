"""Continuous research producer: papers/docs/datasets -> candidate buffer."""

from __future__ import annotations

import threading
import time
from typing import Any

from ..config import Config
from ..db.candidates import add_candidates, count_new, count_new_for_datasets
from ..db.leases import acquire_lease, recently_researched, release_lease
from ..expressions.templates import generate_expressions
from ..logging import get_logger
from ..llm.schedule import llm_allowed
from ..notifications import alert
from ..platform.settings import merge_settings
from ..research.batch import generate_batch
from ..policies.direction import (
    direction_themes_active,
    get_active_direction,
    target_themes,
)
from ..policies import quota_feedback, runtime_control
from ..research.brief import run_brief
from ..research.dataset_finder import discover_for_direction
from ..research.feedback import dataset_feedback
from ..research.matrix import dataset_available, scan as scan_matrix
from ..research.repair import run_repair
from ..research.themes import (
    active_theme_datasets,
    active_themes,
    theme_datasets,
    theme_priority_bonus,
    themed_neutralization,
)
from ..utils.time import utc_now_iso

logger = get_logger("jobs.research_worker")


class ResearchWorker:
    def __init__(
        self,
        config: Config,
        *,
        worker_name: str = "research-a",
    ):
        self.config = config
        self.worker_name = worker_name
        self._stop = threading.Event()
        self._used_datasets: set[str] = set()
        # Rotates theme datasets across fills without permanently blocking them
        # (the old _used_datasets set was never cleared while other regions
        # still had candidates, so ASI generation stopped after one pass).
        self._theme_fill_cursor = 0
        self.low_watermark = int(config.get("research.candidate_low_watermark", 40))
        self.high_watermark = int(config.get("research.candidate_high_watermark", 160))
        self.interval = int(config.get("research.producer_interval_seconds", 300))
        self._cycles = 0

    def _claim_maintenance(self, task: str, ttl_seconds: int) -> bool:
        """Claim a global maintenance task for one interval.

        Both research workers share repair and the Explorer agent. The lease
        is not released explicitly: it expires after ttl_seconds, so exactly
        one worker runs the task per interval.
        """
        return acquire_lease(
            self.config,
            self.worker_name,
            f"__{task}__",
            "GLOBAL",
            0,
            "",
            ttl_seconds=ttl_seconds,
            refresh_existing=False,
        )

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
        for neutralization in ("NONE", "INDUSTRY", "SUBINDUSTRY", "SECTOR"):
            for decay in (0, 4, 12):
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
            priority=int(self.config.get("research.template_priority", 30)),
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

    def _write_research_note(
        self,
        row: dict[str, Any],
        result: dict[str, Any],
        added: int,
    ) -> dict[str, Any]:
        from ..db.research_notes import upsert_note
        from ..research.history import expression_family

        context = result.get("context") or {}
        scout = result.get("scout") or {}
        hypotheses = (result.get("hypotheses") or {}).get("hypotheses") or []
        engineer = result.get("engineer") or {}
        variants = engineer.get("variants") or []
        operators = set(context.get("known_operators") or [])
        families = sorted(
            {
                expression_family(str(variant.get("expression") or ""), operators)
                for variant in variants
                if variant.get("expression")
            }
        )
        open_questions = [
            str(item.get("testable_prediction"))
            for item in hypotheses
            if item.get("testable_prediction")
        ][:5]
        open_questions.extend(str(item) for item in (engineer.get("warnings") or [])[:3])
        directions = [
            str(item.get("thesis"))
            for item in (scout.get("directions") or [])
            if item.get("thesis")
        ][:3]
        feedback = context.get("feedback") or {}
        metrics = feedback.get("metrics") or {}
        best_sharpe = metrics.get("max_sharpe")
        best_fitness = metrics.get("max_fitness")
        summary = (
            f"Cycle {self._cycles} by {self.worker_name}: "
            f"{row['dataset_id']} {row['region']} D{row['delay']} {row['universe']}. "
            f"Scout directions={len(scout.get('directions') or [])}, "
            f"hypotheses={len(hypotheses)}, variants={len(variants)}, added={added}. "
            f"Best Sharpe={best_sharpe}, best Fitness={best_fitness}. "
            f"Top directions: {'; '.join(directions) if directions else 'n/a'}."
        )
        history_entry = {
            "at": utc_now_iso(),
            "worker": self.worker_name,
            "added": added,
            "variants": len(variants),
            "families": families[:10],
            "best_sharpe": best_sharpe,
            "best_fitness": best_fitness,
        }
        note = upsert_note(
            self.config,
            dataset_id=str(row["dataset_id"]),
            region=str(row["region"]),
            delay=row.get("delay"),
            universe=row.get("universe"),
            worker=self.worker_name,
            summary=summary,
            open_questions=open_questions,
            tried_families=families,
            best_sharpe=float(best_sharpe) if best_sharpe is not None else None,
            best_fitness=float(best_fitness) if best_fitness is not None else None,
            failures=feedback.get("failure_counts") or {},
            history_entry=history_entry,
        )
        self._write_note_markdown(row, note, variants)
        return note

    def _write_note_markdown(
        self,
        row: dict[str, Any],
        note: dict[str, Any],
        variants: list[dict[str, Any]],
    ) -> None:
        directory = self.config.reports_dir / "research"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (
            f"{row['dataset_id']}_{row['region']}_D{row['delay']}_{row['universe']}.md"
        )
        lines = [
            f"# {row['dataset_id']} / {row['region']} D{row['delay']} {row['universe']}",
            "",
            f"- Updated: {note.get('updated_at')}",
            f"- Worker: {note.get('worker')}",
            f"- Cycles: {note.get('cycle_count')}",
            f"- Best Sharpe: {note.get('best_sharpe')}",
            f"- Best Fitness: {note.get('best_fitness')}",
            "",
            "## Latest summary",
            "",
            str(note.get("summary") or ""),
            "",
            "## Tried families",
            "",
        ]
        for family in note.get("tried_families") or []:
            lines.append(f"- `{family}`")
        lines += ["", "## Open questions", ""]
        for question in note.get("open_questions") or []:
            lines.append(f"- {question}")
        lines += ["", "## Latest variants", ""]
        for variant in variants[:12]:
            lines.append(f"- `{variant.get('expression')}`")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _select_row(
        self,
        candidates: list[dict[str, Any]],
        cooldown: int,
        lease_ttl: int,
    ) -> tuple[dict[str, Any] | None, int, int]:
        row = None
        cooldown_skips = 0
        lease_skips = 0
        for candidate in candidates:
            if cooldown > 0 and recently_researched(
                self.config,
                str(candidate["dataset_id"]),
                str(candidate["region"]),
                cooldown,
            ):
                cooldown_skips += 1
                logger.info(
                    "Skipping %s/%s: researched within %s minutes",
                    candidate["dataset_id"],
                    candidate["region"],
                    cooldown,
                )
                continue
            if not dataset_available(
                self.config,
                dataset_id=str(candidate["dataset_id"]),
                region=str(candidate["region"]),
                delay=int(candidate.get("delay") or 1),
                universe=str(candidate.get("universe") or ""),
            ):
                logger.info(
                    "Skipping %s/%s: no fields for region/delay/universe",
                    candidate["dataset_id"],
                    candidate["region"],
                )
                self._used_datasets.add(str(candidate["dataset_id"]))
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
                lease_skips += 1
                logger.info(
                    "Skipping %s/%s: leased by another researcher",
                    candidate["dataset_id"],
                    candidate["region"],
                )
                continue
            row = candidate
            break
        return row, cooldown_skips, lease_skips

    def _generator_pool_fill(self, rows: list[dict[str, Any]]) -> int:
        """Fill the NEW buffer with deterministic generator candidates.

        Runs before dataset selection so a lack of eligible/leased datasets
        (the usual starvation case) does not block the only reliable producer.
        """
        pool_low = int(self.config.get("research.generator_pool_low", 80))
        pool_high = int(self.config.get("research.generator_pool_high", 280))
        pool_batch = int(self.config.get("research.generator_pool_batch", 200))
        lease_seconds = int(
            self.config.get("research.generator_pool_lease_seconds", 300)
        )
        current_new = count_new(self.config)
        # A full buffer of regular USA/EUR candidates must not stop the active
        # theme from producing. Track the theme's own NEW supply separately.
        direction = get_active_direction(self.config) or {}
        theme_regions = []
        if direction.get("region"):
            theme_regions.append(str(direction.get("region")))
        theme_regions.extend(
            str(item)
            for item in (self.config.get("research.co_priority_regions") or [])
        )
        theme_low = int(self.config.get("research.theme_pool_low", 120))
        theme_datasets_by_region: dict[str, set[str]] = {}
        theme_new_by_region: dict[str, int] = {}
        for region in dict.fromkeys(theme_regions):
            datasets = active_theme_datasets(
                self.config,
                region=region,
                delay=int(direction.get("delay") or 1),
            )
            theme_datasets_by_region[region] = datasets
            theme_new_by_region[region] = (
                count_new_for_datasets(self.config, datasets) if datasets else 0
            )
        need_regions = [
            region
            for region, datasets in theme_datasets_by_region.items()
            if datasets and theme_new_by_region[region] < theme_low
        ]
        need_theme = bool(need_regions)
        if (
            not bool(self.config.get("research.generator_pool_enabled", True))
            or pool_batch <= 0
            or (current_new >= pool_low and not need_theme)
            or not self._claim_maintenance("generator_pool", lease_seconds)
        ):
            return 0
        if need_theme:
            target = max(
                50,
                min(
                    pool_batch,
                    theme_low
                    - min(theme_new_by_region[region] for region in need_regions),
                ),
            )
        else:
            target = min(pool_batch, max(1, pool_high - current_new))
        added_total = 0
        seen: set[str] = set()
        try:
            from ..research.generator_service import generate_for_dataset

            ordered = list(rows)
            if need_theme:
                # Interleave the co-priority regions so a full ASI theme cannot
                # consume every fill before GLB gets a dataset.
                buckets: list[list[dict[str, Any]]] = []
                for region in need_regions:
                    region_rows = [
                        row
                        for row in rows
                        if str(row.get("region") or "").upper() == region
                    ]
                    if region_rows:
                        offset = self._theme_fill_cursor % len(region_rows)
                        buckets.append(region_rows[offset:] + region_rows[:offset])
                ordered = []
                while any(buckets):
                    for bucket in buckets:
                        if bucket:
                            ordered.append(bucket.pop(0))
            processed = 0
            for row in ordered:
                dataset_id = str(row.get("dataset_id") or "")
                if not dataset_id or dataset_id in seen:
                    continue
                if not need_theme and dataset_id in self._used_datasets:
                    continue
                seen.add(dataset_id)
                processed += 1
                if len(seen) > 3:
                    break
                generated = generate_for_dataset(
                    self.config,
                    dataset_id=dataset_id,
                    region=str(row.get("region") or "USA"),
                    delay=int(row.get("delay") or 1),
                    universe=str(row.get("universe") or "TOP3000"),
                    limit=target,
                    seed=int(time.time()),
                )
                added = int(generated.get("added") or 0)
                added_total += added
                logger.info(
                    "Generator pool %s: dataset=%s %s generated, %s added (target=%s, new_before=%s, skipped=%s)",
                    self.worker_name,
                    dataset_id,
                    generated.get("generated", 0),
                    added,
                    target,
                    current_new,
                    generated.get("skipped") or "-",
                )
                # Rotate across theme datasets instead of re-generating the
                # same top-scored one every cycle. A saturated dataset is also
                # marked used so the next fill moves on.
                if not need_theme:
                    self._used_datasets.add(dataset_id)
                if added > 0 and not need_theme:
                    break
            if need_theme and ordered:
                self._theme_fill_cursor = (
                    self._theme_fill_cursor + max(1, processed)
                ) % len(ordered)
            if added_total == 0:
                release_lease(
                    self.config,
                    self.worker_name,
                    "__generator_pool__",
                    "GLOBAL",
                    0,
                    "",
                )
        except Exception:  # noqa: BLE001
            logger.exception("Generator pool fill failed")
        return added_total

    def run_once(self, direction: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.paused():
            return {"paused": True, "added": 0}
        if quota_feedback.hold_active(self.config):
            return {"quota_hold": True, "added": 0}
        if not runtime_control.research_enabled(self.config):
            return {"director_paused": True, "added": 0}
        if runtime_control.is_hold(self.config):
            return {"director_hold": True, "added": 0}
        direction = direction or get_active_direction(self.config)
        # A theme-driven direction whose target theme has expired would keep
        # generating candidates that can never match a campaign. Report it
        # once so the director can be repointed instead of burning quota.
        if direction and target_themes(direction) and not direction_themes_active(
            self.config, direction
        ):
            logger.warning(
                "Direction %s targets theme(s) %s but none are active for region %s; "
                "candidates cannot match a campaign",
                direction.get("id"),
                target_themes(direction),
                direction.get("region"),
            )
        current = count_new(self.config)
        template_buffer = int(
            self.config.get("research.template_low_watermark", 40)
        )
        if template_buffer > 0:
            # Curated templates convert ~10x better than generator permutations
            # (47% vs 2% gate pass). Keep them topped up independently of the
            # generator pool, otherwise hundreds of weak permutations keep the
            # total buffer above the watermark and templates never get seeded.
            from ..db.connection import connection

            with connection(self.config) as conn:
                template_new = int(
                    conn.execute(
                        "SELECT COUNT(*) AS n FROM expression_candidates "
                        "WHERE status = 'NEW' AND source = 'template'"
                    ).fetchone()["n"]
                    or 0
                )
            if template_new < template_buffer:
                seeded = self.seed_templates(direction)
                if seeded:
                    logger.info(
                        "Seeded %s template candidates (template buffer %s/%s)",
                        seeded,
                        template_new,
                        template_buffer,
                    )
                current = count_new(self.config)
        if current < self.high_watermark and self._claim_maintenance(
            "repair", int(self.config.get("research.repair_interval_seconds", 1800))
        ):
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
        # Scan the configured multi-region set even when a direction exists.
        # The direction's region is prioritised, not used as a hard filter.
        regions = [
            str(item).upper()
            for item in (
                self.config.get("research.brief_regions")
                or ["EUR", "GLB", "ASI", "USA"]
            )
        ]
        co_regions = [
            str(item).upper()
            for item in (self.config.get("research.co_priority_regions") or [])
            if item
        ]
        if direction and direction.get("region"):
            region = str(direction["region"]).upper()
            ordered = [region] + [item for item in co_regions if item != region]
            regions = ordered + [item for item in regions if item not in ordered]
        allowlist = {str(item) for item in (self.config.get("research.dataset_allowlist") or [])}
        preferred = {
            str(item) for item in (self.config.get("research.preferred_datasets") or [])
        }
        scan_limit = (
            max(
                30,
                int(self.config.get("research.direction_scan_limit", 40)),
            )
            if direction
            else (max(8, len(allowlist) * 6) if allowlist else 8)
        )
        max_alpha_count = self.config.get("research.max_dataset_alpha_count")
        rows = scan_matrix(
            self.config,
            regions=regions,
            max_pairs=int(self.config.get("research.brief_max_pairs", 3)),
            min_coverage=0.6,
            max_alpha_count=int(max_alpha_count) if max_alpha_count else None,
            limit=scan_limit,
        )
        if direction:
            target_universe = str(direction.get("universe") or "")
            target_delay = direction.get("delay")
            target_region = str(direction.get("region") or "").upper()
            target_family = str(direction.get("dataset_family") or "").lower()
            co_active = bool(co_regions) and target_region in co_regions
            if target_region:
                # With co-priority themes (ASI + GLB) keep both regions; the
                # direction's region is not a hard filter.
                if co_active:
                    region_rows = [
                        row
                        for row in rows
                        if str(row.get("region") or "").upper() in co_regions
                    ]
                else:
                    region_rows = [
                        row
                        for row in rows
                        if str(row.get("region") or "").upper() == target_region
                    ]
                if len(region_rows) >= 3:
                    rows = region_rows
            if not co_active:
                filtered = []
                for row in rows:
                    if target_universe and str(row.get("universe") or "") != target_universe:
                        continue
                    if target_delay is not None:
                        try:
                            if int(row.get("delay")) != int(target_delay):
                                continue
                        except (TypeError, ValueError):
                            continue
                    filtered.append(row)
                if filtered:
                    rows = filtered
            if target_family and not co_active:
                family_rows = [
                    row
                    for row in rows
                    if target_family
                    in (
                        " ".join(
                            str(row.get(key) or "")
                            for key in ("dataset_id", "name", "category", "subcategory")
                        )
                    ).lower()
                ]
                if family_rows:
                    rows = family_rows
        excluded_datasets = {
            str(item).lower()
            for item in (self.config.get("research.excluded_datasets") or [])
        }
        if excluded_datasets:
            kept_rows = [
                row
                for row in rows
                if str(row.get("dataset_id") or "").lower() not in excluded_datasets
            ]
            if len(kept_rows) != len(rows):
                logger.info(
                    "Excluded %s datasets from research: %s",
                    len(rows) - len(kept_rows),
                    ", ".join(sorted(excluded_datasets)),
                )
            rows = kept_rows

        theme_cache: dict[tuple[str, int], set[str]] = {}
        scored_rows = []
        skipped_rows = []
        skip_avg_sharpe = float(
            self.config.get("research.dataset_skip_avg_sharpe", 0.0)
        )
        for row in rows:
            theme_key = (str(row["region"]), int(row["delay"]))
            if theme_key not in theme_cache:
                theme_cache[theme_key] = {
                    str(dataset_id)
                    for theme in active_themes(
                        self.config,
                        region=row["region"],
                        delay=row["delay"],
                    )
                    for dataset_id in theme_datasets(theme, row["region"])
                }
            theme_preferred = theme_cache[theme_key]
            region_upper = str(row["region"]).upper()
            grouping_only = {
                str(item).lower()
                for item in (self.config.get("research.grouping_only_datasets") or [])
            }
            if str(row["dataset_id"]).lower() in grouping_only:
                skipped_rows.append(dict(row))
                logger.info(
                    "Skipping grouping-only dataset %s", row["dataset_id"]
                )
                continue
            theme_strict = (
                region_upper == "GLB"
                and bool(self.config.get("research.glb_theme_datasets_only", True))
            ) or (
                region_upper == "ASI"
                and bool(self.config.get("research.asi_theme_datasets_only", True))
            )
            if (
                theme_strict
                and theme_preferred
                and str(row["dataset_id"]) not in theme_preferred
                and str(row["dataset_id"]) not in allowlist
                and str(row["dataset_id"]) not in preferred
            ):
                row = dict(row)
                row["_theme_ineligible"] = True
                skipped_rows.append(row)
                logger.info(
                    "Skipping %s dataset %s: not in the active theme datasets",
                    region_upper,
                    row["dataset_id"],
                )
                continue
            feedback = dataset_feedback(self.config, row["dataset_id"])
            metrics = feedback.get("metrics") or {}
            evaluated = int(metrics.get("evaluated") or 0)
            avg_sharpe = float(metrics.get("avg_sharpe") or 0.0)
            avg_turnover = float(metrics.get("avg_turnover") or 0.0)
            max_sharpe = float(metrics.get("max_sharpe") or 0.0)
            max_fitness = float(metrics.get("max_fitness") or 0.0)
            min_best_sharpe = float(self.config.get("research.gating_min_best_sharpe", 1.0))
            min_best_fitness = float(self.config.get("research.gating_min_best_fitness", 0.8))
            min_evaluated = int(self.config.get("research.gating_min_evaluated", 50))
            promising = max_sharpe >= min_best_sharpe or max_fitness >= min_best_fitness
            row = dict(row)
            row["_feedback_score"] = avg_sharpe
            row["_theme_score"] = (
                float(self.config.get("research.theme_dataset_boost", 0.5))
                if str(row["dataset_id"]) in theme_preferred
                else 0.0
            )
            if (
                str(row["dataset_id"]) not in allowlist
                and str(row["dataset_id"]) not in preferred
                and str(row["dataset_id"]) not in theme_preferred
                and evaluated >= min_evaluated
                and not promising
                and (avg_sharpe < skip_avg_sharpe or avg_turnover > 0.8)
            ):
                skipped_rows.append(row)
                logger.info(
                    "Skipping dataset %s: evaluated=%s avg_sharpe=%.2f max_sharpe=%.2f max_fitness=%.2f",
                    row["dataset_id"],
                    evaluated,
                    avg_sharpe,
                    max_sharpe,
                    max_fitness,
                )
                continue
            scored_rows.append(row)
        # Never let the feedback gate starve research: if too few datasets
        # survive, reuse the skipped ones instead of returning no candidates.
        min_eligible = int(self.config.get("research.min_eligible_datasets", 5))
        if len(scored_rows) < min_eligible and skipped_rows:
            reusable = [
                row for row in skipped_rows if not row.get("_theme_ineligible")
            ]
            logger.info(
                "Only %s eligible datasets; reusing %s skipped datasets to avoid starvation",
                len(scored_rows),
                len(reusable),
            )
            scored_rows.extend(reusable)
        scored_rows.sort(
            key=lambda item: item.get("score", 0)
            + 0.1 * item.get("_feedback_score", 0)
            + item.get("_theme_score", 0),
            reverse=True,
        )
        candidates = [row for row in scored_rows if row["dataset_id"] not in self._used_datasets]
        if not candidates:
            candidates = scored_rows
            self._used_datasets.clear()
        # Fill the NEW buffer before the dataset lease/cooldown gate. A dataset
        # outage must not stop the deterministic generator.
        if scored_rows:
            self._generator_pool_fill(list(candidates or scored_rows))
        if not candidates:
            added = self._fallback_templates(direction)
            return {"added": added, "source": "template", "reason": "no_matrix_rows"}

        cooldown = int(self.config.get("research.dataset_cooldown_minutes", 120))
        lease_ttl = int(self.config.get("research.lease_ttl_seconds", 1800))
        row, cooldown_skips, lease_skips = self._select_row(
            candidates, cooldown, lease_ttl
        )
        recovery: dict[str, Any] = {}
        if row is None and current < self.low_watermark and bool(
            self.config.get("research.expand_on_starvation", True)
        ):
            exploration_regions = [
                str(item).upper()
                for item in (self.config.get("research.exploration_regions") or [])
            ]
            recovery_regions = list(
                dict.fromkeys(
                    ([str(direction["region"]).upper()] if direction and direction.get("region") else [])
                    + (exploration_regions or ["USA", "EUR", "GLB"])
                )
            )
            expanded = scan_matrix(
                self.config,
                regions=recovery_regions,
                max_pairs=int(self.config.get("research.brief_max_pairs", 3)),
                min_coverage=0.6,
                limit=max(30, int(self.config.get("research.direction_scan_limit", 40))),
            )
            row, extra_cooldown, extra_lease = self._select_row(
                expanded, cooldown, lease_ttl
            )
            cooldown_skips += extra_cooldown
            lease_skips += extra_lease
            recovery = {"expanded_scan": True, "regions": recovery_regions}
            if row is None and bool(
                self.config.get("research.idea_first_enabled", True)
            ):
                idea_rows = discover_for_direction(
                    self.config,
                    direction,
                    region=str((direction or {}).get("region") or "USA"),
                    delay=int((direction or {}).get("delay") or 1),
                    universe=str((direction or {}).get("universe") or "TOP3000"),
                    limit=12,
                )
                if idea_rows:
                    row, extra_cooldown, extra_lease = self._select_row(
                        idea_rows, cooldown, lease_ttl
                    )
                    cooldown_skips += extra_cooldown
                    lease_skips += extra_lease
                    recovery = {
                        "idea_first": True,
                        "datasets": [item.get("dataset_id") for item in idea_rows[:5]],
                    }
            if row is None and expanded:
                # Last resort: re-research the oldest dataset even if it is
                # still in cooldown. A lease is still respected.
                row, _, extra_lease = self._select_row(expanded, 0, lease_ttl)
                lease_skips += extra_lease
                recovery = {"starvation_override": True}
        if row is None:
            reason = "all_in_cooldown" if cooldown_skips >= lease_skips else "all_leased"
            logger.info(
                "Research producer %s: no eligible dataset (%s cooldown, %s leased)",
                self.worker_name,
                cooldown_skips,
                lease_skips,
            )
            return {
                "skipped": reason,
                "cooldown_skips": cooldown_skips,
                "lease_skips": lease_skips,
                "added": 0,
            }
        if recovery:
            logger.info(
                "Research producer %s: starvation recovery %s -> %s/%s",
                self.worker_name,
                recovery,
                row.get("dataset_id"),
                row.get("region"),
            )

        lease_key = (
            str(row["dataset_id"]),
            str(row["region"]),
            row.get("delay"),
            row.get("universe"),
        )
        self._used_datasets.add(row["dataset_id"])
        configured_neutralization = str(
            self.config.get("research.brief_neutralization", "SLOW_AND_FAST")
        )
        base_neutralization = (
            themed_neutralization(
                self.config,
                str(row["region"]),
                int(row["delay"]),
                row.get("universe"),
                current=configured_neutralization,
            )
            or configured_neutralization
        )
        dataset_ids = [row["dataset_id"]]
        secondary = None
        if bool(self.config.get("research.multi_dataset_enabled", True)):
            secondary = next(
                (
                    item
                    for item in candidates[1:]
                    if item["dataset_id"] != row["dataset_id"]
                    and item.get("region") == row.get("region")
                    and item.get("delay") == row.get("delay")
                    and item.get("universe") == row.get("universe")
                ),
                None,
            )
            if secondary:
                dataset_ids.append(secondary["dataset_id"])

        # Deterministic pool fill first, before the LLM brief. The early
        # call above normally already filled the buffer; this keeps the
        # selected row's context in the mix when the lease is still free.
        generator_added = self._generator_pool_fill([row] + list(candidates))
        if secondary and bool(self.config.get("research.cross_dataset_enabled", True)):
            try:
                from ..research.generator_service import generate_cross_dataset

                cross = generate_cross_dataset(
                    self.config,
                    primary_dataset=str(row["dataset_id"]),
                    secondary_dataset=str(secondary["dataset_id"]),
                    region=str(row["region"]),
                    delay=int(row["delay"]),
                    universe=str(row["universe"]),
                    limit=int(self.config.get("research.cross_dataset_limit", 12)),
                )
                generator_added += int(cross.get("added") or 0)
            except Exception:  # noqa: BLE001
                logger.exception("Cross-dataset generation failed")

        llm_interval = int(
            self.config.get("research.llm_brief_interval_seconds", 1800)
        )
        if not llm_allowed(self.config):
            release_lease(self.config, self.worker_name, *lease_key)
            logger.info(
                "Skipping LLM brief %s: peak pricing window",
                self.worker_name,
            )
            return {
                "skipped": "llm_peak_pause",
                "dataset_id": row["dataset_id"],
                "region": row["region"],
                "delay": row["delay"],
                "universe": row["universe"],
                "added": generator_added,
                "generator_added": generator_added,
                "new_buffer": count_new(self.config),
            }
        if not self._claim_maintenance("llm_brief", llm_interval):
            release_lease(self.config, self.worker_name, *lease_key)
            logger.info(
                "Skipping LLM brief %s: interval %ss not elapsed",
                self.worker_name,
                llm_interval,
            )
            return {
                "skipped": "llm_brief_interval",
                "dataset_id": row["dataset_id"],
                "region": row["region"],
                "delay": row["delay"],
                "universe": row["universe"],
                "added": generator_added,
                "generator_added": generator_added,
                "new_buffer": count_new(self.config),
            }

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
                explore=self._claim_maintenance(
                    "explorer",
                    int(self.config.get("research.explorer_interval_seconds", 21600)),
                ),
                save=True,
                submit=False,
                direction=direction,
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
                    "neutralization": base_neutralization,
                    "decay": 0,
                    "truncation": defaults.get("truncation", 0.08),
                    **overrides,
                },
            )
            hypothesis = variant.get("rationale")
            priority = int(variant.get("priority", 50))
            bonus, theme_names = theme_priority_bonus(
                self.config, settings, str(row["dataset_id"])
            )
            if bonus:
                priority = max(0, priority - bonus)
                suffix = "theme: " + ", ".join(theme_names)
                hypothesis = f"{hypothesis} | {suffix}" if hypothesis else suffix
            items.append(
                {
                    "expression": expression,
                    "settings": settings,
                    "hypothesis": hypothesis,
                    "priority": priority,
                }
            )

        context = result.get("context") or {}
        exploration_ids = [
            str(item) for item in context.get("exploration_dataset_ids") or []
        ]
        candidate_dataset_ids = list(dict.fromkeys(list(dataset_ids) + exploration_ids))
        candidate_direction_id = (direction or {}).get("id")
        batch_added = 0
        batch_floor = int(self.config.get("research.batch_low_watermark", 60))
        if (
            bool(self.config.get("research.batch_generation_enabled", True))
            and current < batch_floor
        ):
            try:
                batch_items = generate_batch(
                    self.config,
                    fields=list(context.get("fields") or []),
                    settings={
                        "region": row["region"],
                        "delay": row["delay"],
                        "universe": row["universe"],
                        "neutralization": base_neutralization,
                        "decay": 0,
                        "truncation": defaults.get("truncation", 0.08),
                    },
                    known_operators=set(context.get("known_operators") or []),
                    history=list(context.get("factor_history") or []),
                    limit=int(self.config.get("research.batch_target", 8)),
                    pool_size=int(self.config.get("research.batch_pool_size", 240)),
                    per_field=int(self.config.get("research.batch_per_field", 4)),
                    per_family=int(self.config.get("research.batch_per_family", 3)),
                    per_pattern=int(self.config.get("research.batch_per_pattern", 2)),
                )
            except Exception:  # noqa: BLE001
                logger.exception("Batch generation failed")
                batch_items = []
            if batch_items:
                for item in batch_items:
                    bonus, theme_names = theme_priority_bonus(
                        self.config,
                        item.get("settings") or {},
                        str(row["dataset_id"]),
                    )
                    if bonus:
                        item["priority"] = max(
                            0, int(item.get("priority", 55)) - bonus
                        )
                        suffix = "theme: " + ", ".join(theme_names)
                        item["hypothesis"] = (
                            f"{item.get('hypothesis')} | {suffix}"
                            if item.get("hypothesis")
                            else suffix
                        )
                batch_added = add_candidates(
                    self.config,
                    batch_items,
                    source="batch",
                    direction_id=candidate_direction_id,
                    dataset_id=row["dataset_id"],
                    dataset_ids=candidate_dataset_ids,
                    region=row["region"],
                    delay=row["delay"],
                    universe=row["universe"],
                    priority=55,
                )
                logger.info(
                    "Batch producer %s: %s generated, %s added",
                    self.worker_name,
                    len(batch_items),
                    batch_added,
                )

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
        added += batch_added
        added += generator_added
        if added == 0:
            added = self._fallback_from_fields(row, result, direction)
        if added == 0:
            added = self._fallback_templates(direction)
        try:
            self._write_research_note(row, result, added)
        except Exception:  # noqa: BLE001
            logger.exception("Research note write failed")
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
            "batch_added": batch_added,
            "generator_added": generator_added,
            "recovery": recovery,
            "new_buffer": count_new(self.config),
        }

    def run_forever(self) -> None:
        logger.info("Research producer %s started", self.worker_name)
        if self.worker_name == "research-a":
            try:
                if (
                    count_new(self.config) == 0
                    and not quota_feedback.hold_active(self.config)
                ):
                    seeded = self.seed_templates(None)
                    logger.info("Research producer seeded %s template candidates", seeded)
            except Exception:  # noqa: BLE001
                logger.exception("Template seeding failed")
        else:
            # Stagger the second worker so both do not hit the LLM at once.
            self._stop.wait(
                float(self.config.get("research.explorer_start_delay_seconds", 45))
            )
        while not self._stop.is_set():
            started = time.time()
            result: dict[str, Any] = {}
            try:
                result = self.run_once()
                logger.info("Research producer %s result: %s", self.worker_name, result)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Research producer %s failed", self.worker_name)
                alert(self.config, "ERROR", "research_producer_failed", str(exc))
            # Keep researching continuously: only wait for the part of the
            # interval that the cycle did not already consume.
            elapsed = time.time() - started
            wait = max(0.0, self.interval - elapsed)
            if result.get("skipped") in {"all_leased", "all_in_cooldown"}:
                # Every candidate is leased or in cooldown; back off longer
                # instead of hammering the matrix scan.
                wait = max(wait, 300.0)
            self._stop.wait(wait)
        logger.info("Research producer %s stopped", self.worker_name)
