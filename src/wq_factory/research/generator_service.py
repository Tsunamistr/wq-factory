"""Research-conditioned generator service.

This is the only place where generator output becomes write traffic.  It reads
the current research context (fields, factor history, check feedback and the
active direction), calls the pure generator library, then enqueues candidates
through :func:`wq_factory.db.candidates.add_candidates`.

Write safety:

* candidates go through the existing DB layer, never raw SQL;
* ``expression_hash + settings`` makes repeated calls idempotent;
* the source is recorded as ``generator`` and the hypothesis carries the
  generator, pattern, dataset and research rationale for auditability;
* ``data/PAUSED`` and the NEW-candidate high-water mark stop accidental floods.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Sequence

from ..config import Config
from ..db.candidates import add_candidates, count_new, filter_existing
from ..expressions.arity import build_specs
from ..logging import get_logger
from ..platform.client import PlatformClient
from ..platform.settings import merge_settings
from ..policies.direction import get_active_direction
from ..policies import quota_feedback, runtime_control
from ..research.feedback import dataset_feedback
from ..research.fields import scan_fields, signal_fields
from ..research.zero_fields import build_zero_field_items, zero_usage_fields
from .workshop import build_workshop_items
from ..research.generators import (
    DEFAULT_GENERATORS,
    generate,
    list_generators,
)
from ..research.history import factor_history
from ..research.operators import local_operator_catalog
from ..research.themes import themed_neutralization

logger = get_logger("research.generator_service")

_CATALOG_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CATALOG_LOCK = threading.Lock()
_CATALOG_TTL = 3600.0


def list_generator_catalog() -> dict[str, Any]:
    return {
        "generators": list_generators(),
        "default": list(DEFAULT_GENERATORS),
    }


def _diversity(items: Sequence[dict[str, Any]]) -> dict[str, int]:
    return {
        "fields": len({str(item.get("field_id") or "") for item in items if item.get("field_id")}),
        "patterns": len({str(item.get("pattern") or "") for item in items if item.get("pattern")}),
        "generators": len({str(item.get("generator") or "") for item in items if item.get("generator")}),
        "families": len({str(item.get("family") or "") for item in items if item.get("family")}),
    }


def _platform_catalog(config: Config) -> dict[str, Any]:
    """Fetch operators once per hour; degrade to an empty catalog on failure."""
    key = str(config.root)
    now = time.monotonic()
    with _CATALOG_LOCK:
        cached = _CATALOG_CACHE.get(key)
        if cached and now - cached[0] < _CATALOG_TTL:
            return cached[1]
    catalog: dict[str, Any]
    # Operators are static and downloaded locally; use the local catalog first
    # and only ask the platform if the local file is missing/invalid.
    operators = local_operator_catalog(config)
    if not operators:
        try:
            operators = PlatformClient.from_config(config).get_operators()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Generator operator catalog unavailable: %s", exc)
            operators = []
    if operators:
        names = {
            str(item.get("name"))
            for item in operators
            if item.get("name")
        }
        catalog = {"operators": names, "specs": build_specs(operators)}
    else:
        catalog = {"operators": set(), "specs": {}}
    with _CATALOG_LOCK:
        _CATALOG_CACHE[key] = (time.monotonic(), catalog)
    return catalog


def build_generation_inputs(
    config: Config,
    *,
    dataset_id: str,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    max_fields: int = 30,
    focus_fields: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Read the research context used to condition generation."""
    if str(region or "").upper() == "ASI":
        # The workshop's verified fields (anl69_epsl_..., mdl138_vd_3idp) sit
        # deeper than the top 30; scan a wider pool so they can be selected.
        max_fields = max(int(max_fields), 200)
    fields = scan_fields(
        config,
        dataset_id=dataset_id,
        region=region,
        delay=delay,
        universe=universe,
        limit=max(1, int(max_fields)),
    )
    # Keep VECTOR (event) fields out of the general generator: operators like
    # ts_zscore/ts_rank/quantile reject event inputs. The ASI templates wrap
    # them in vec_avg explicitly, so they get a separate list.
    vector_fields: list[dict[str, Any]] = []
    if str(region or "").upper() == "ASI":
        vector_fields = signal_fields(
            scan_fields(
                config,
                dataset_id=dataset_id,
                region=region,
                delay=delay,
                universe=universe,
                data_type="VECTOR",
                limit=max(1, int(max_fields)),
            )
        )
    catalog = _platform_catalog(config)
    known_operators = set(catalog.get("operators") or ())
    history = factor_history(
        config,
        known_operators,
        limit=50,
        dataset_id=dataset_id,
    )
    feedback = dataset_feedback(config, dataset_id)
    direction = get_active_direction(config) or {}
    region_key = str(region or "USA").upper()
    configured = str(config.get("research.brief_neutralization", "SLOW_AND_FAST"))
    # Region-specific starting point from the workshop guidance (ASI: SLOW,
    # decay 4, max_trade ON) wins over the generic default.
    region_neutralizations = config.get("research.region_neutralizations") or {}
    region_neutralization = str(region_neutralizations.get(region_key) or "")
    neutralization = (
        region_neutralization
        or themed_neutralization(
            config,
            region,
            int(delay),
            universe,
            current=configured,
        )
        or configured
    )
    region_decay = config.get("research.region_decay") or {}
    region_decay_ladder = config.get("research.region_decay_ladder") or {}
    region_max_trade = config.get("research.region_max_trade") or {}
    # A single decay value for every candidate produces one holding horizon,
    # which is exactly the concentration the orthogonal theme punishes. When a
    # ladder is configured, rotate through it deterministically per dataset so
    # fast and slow signals coexist in the same pipeline.
    decay = int(region_decay.get(region_key) or 0)
    ladder = region_decay_ladder.get(region_key)
    if isinstance(ladder, (list, tuple)) and ladder:
        choice = sum(ord(ch) for ch in str(dataset_id)) + int(delay)
        try:
            decay = int(ladder[choice % len(ladder)])
        except (TypeError, ValueError):
            pass
    settings = merge_settings(
        config,
        {
            "region": region_key,
            "delay": int(delay),
            "universe": universe,
            "neutralization": neutralization,
            "decay": decay,
            "truncation": config.simulation_defaults.get("truncation", 0.08),
            "max_trade": str(
                region_max_trade.get(region_key)
                or config.simulation_defaults.get("max_trade", "OFF")
            ),
        },
    )
    return {
        "fields": fields,
        "vector_fields": vector_fields,
        "focus_fields": list(focus_fields or []),
        "known_operators": known_operators,
        "operator_specs": dict(catalog.get("specs") or {}),
        "history": history,
        "feedback": feedback,
        "direction": direction,
        "settings": settings,
        "neutralization": neutralization,
    }


def generate_for_dataset(
    config: Config,
    *,
    dataset_id: str,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    generators: Sequence[str] | None = None,
    limit: int | None = None,
    focus_fields: Sequence[str] | None = None,
    seed_expressions: Sequence[str] | None = None,
    rationale: str = "",
    extended_groups: bool | None = None,
    windows: Sequence[int] | None = None,
    max_fields: int = 30,
    priority: int | None = None,
    seed: int = 0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Generate candidates for one dataset and enqueue them by default.

    ``dry_run=True`` returns the generated batch without writing it.
    """
    buffer_remaining: int | None = None
    if not dry_run:
        if (config.data_dir / "PAUSED").exists():
            return {
                "dataset_id": dataset_id,
                "generated": 0,
                "added": 0,
                "skipped": "paused",
                "items": [],
            }
        if quota_feedback.hold_active(config) or runtime_control.is_hold(config):
            return {
                "dataset_id": dataset_id,
                "generated": 0,
                "added": 0,
                "skipped": "quota_hold",
                "items": [],
            }
        max_buffer = int(config.get("research.generator_max_new_buffer", 2000))
        current_new = count_new(config)
        if current_new >= max_buffer:
            return {
                "dataset_id": dataset_id,
                "generated": 0,
                "added": 0,
                "skipped": "candidate_buffer_full",
                "new_buffer": current_new,
                "max_buffer": max_buffer,
                "items": [],
            }
        buffer_remaining = max(0, max_buffer - current_new)

    inputs = build_generation_inputs(
        config,
        dataset_id=dataset_id,
        region=region,
        delay=delay,
        universe=universe,
        max_fields=max_fields,
        focus_fields=focus_fields,
    )
    if not inputs["fields"] and not focus_fields:
        return {
            "dataset_id": dataset_id,
            "generated": 0,
            "added": 0,
            "skipped": "no_fields",
            "items": [],
        }

    direction = inputs.get("direction") or {}
    effective_rationale = str(rationale or direction.get("thesis") or "").strip()[:400]
    effective_limit = int(
        limit
        if limit is not None
        else config.get("research.generator_default_limit", 8)
    )
    effective_limit = max(
        1,
        min(effective_limit, int(config.get("research.generator_max_batch", 1000))),
    )
    if buffer_remaining is not None:
        effective_limit = max(1, min(effective_limit, buffer_remaining))
    # The candidate table keeps every historical expression behind a UNIQUE
    # hash index, so a deterministic generator that always emits its top-N
    # scores adds nothing once those rows exist. Oversample a much deeper pool
    # and drop expressions that were already tried, retrying with different
    # score jitter until the requested number of genuinely new items is met.
    oversample = max(1, int(config.get("research.generator_oversample", 6)))
    tries = max(1, int(config.get("research.generator_oversample_tries", 3)))
    generator_max_batch = int(config.get("research.generator_max_batch", 1000))
    pool_limit = min(
        generator_max_batch, max(effective_limit, effective_limit * oversample)
    )
    pool_size = max(
        int(config.get("research.generator_pool_size", 600)), pool_limit * 8
    )
    base_seed = int(seed or time.time())
    from .themes import active_themes

    cluster_theme = (
        str(region or "").upper() == "GLB"
        and any(
            str(theme.get("kind") or "") == "cluster"
            for theme in active_themes(config, region="GLB", delay=int(delay))
        )
    )
    # The D1 Orthogonal theme rewards signal that is independent of the pool.
    # It is the opposite construction to Cluster: strip shared factor variance
    # instead of preserving industry structure.
    orthogonal_theme = any(
        str(theme.get("kind") or "") == "orthogonal"
        for theme in active_themes(config, region=region, delay=int(delay))
    )
    if cluster_theme:
        base_generators = list(generators or DEFAULT_GENERATORS)
        # group/group_compare/pair are within-industry constructions; they do
        # not build an industry-aggregated book and rarely pass CLUSTER_TEST.
        generators = [
            name
            for name in base_generators
            if name not in {"group", "group_compare", "pair"}
        ]

    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _generate_once(pool_seed: int) -> list[dict[str, Any]]:
        return generate(
            fields=inputs["fields"],
            seed_expressions=seed_expressions,
            known_operators=inputs["known_operators"],
            operator_specs=inputs["operator_specs"],
            settings=inputs["settings"],
            region=str(region or "USA").upper(),
            dataset_id=dataset_id,
            generators=generators,
            focus_fields=focus_fields,
            rationale=effective_rationale,
            limit=pool_limit,
            pool_size=pool_size,
            per_field=int(config.get("research.generator_per_field", 4)),
            per_family=int(config.get("research.generator_per_family", 3)),
            per_pattern=int(config.get("research.generator_per_pattern", 2)),
            per_generator=int(config.get("research.generator_per_generator", 2)),
            max_operators=int(config.get("research.generator_max_operators", 8)),
            max_fields=int(config.get("research.generator_max_fields", 3)),
            windows=windows or config.get("research.generator_windows") or None,
            extended_groups=(
                bool(config.get("research.generator_extended_groups", False))
                if extended_groups is None
                else bool(extended_groups)
            ),
            feedback=inputs["feedback"],
            history=inputs["history"],
            seed_per_field=int(config.get("research.generator_seed_per_field", 2)),
            seed=pool_seed,
            custom_priority=priority,
            max_ladder_order=int(config.get("research.order_ladder_max_order", 1)),
        )

    for attempt in range(tries):
        pool_seed = base_seed if attempt == 0 else base_seed + attempt * 7919
        batch = _generate_once(pool_seed)
        if dry_run:
            items = batch
            break
        fresh = filter_existing(config, batch)
        for item in fresh:
            key = f"{item.get('expression')}|{item.get('settings')}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            items.append(item)
        if len(items) >= effective_limit:
            break

    if str(region or "").upper() == "ASI" and bool(
        config.get("research.asi_templates", True)
    ):
        try:
            from .asi import build_asi_items

            asi_items = build_asi_items(
                fields=inputs["fields"] + inputs.get("vector_fields", []),
                settings=inputs["settings"],
                dataset_id=dataset_id,
                region=str(region),
                known_operators=inputs["known_operators"],
                operator_specs=inputs["operator_specs"],
                limit=int(config.get("research.asi_template_limit", 8)),
                max_operators=int(config.get("research.generator_max_operators", 8)),
                max_fields=int(config.get("research.generator_max_fields", 3)),
            )
            if asi_items:
                items = asi_items + items
                logger.info(
                    "ASI templates dataset=%s items=%s", dataset_id, len(asi_items)
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("ASI templates failed for %s: %s", dataset_id, exc)

    if cluster_theme and bool(config.get("research.cluster_templates", True)):
        try:
            from .cluster import build_cluster_items
            cluster_items = build_cluster_items(
                fields=inputs["fields"],
                settings=inputs["settings"],
                dataset_id=dataset_id,
                region=str(region),
                known_operators=inputs["known_operators"],
                operator_specs=inputs["operator_specs"],
                limit=int(config.get("research.cluster_template_limit", 12)),
                max_operators=int(config.get("research.generator_max_operators", 8)),
                max_fields=int(config.get("research.generator_max_fields", 3)),
            )
            if cluster_items:
                items = cluster_items + items
                logger.info(
                    "Cluster templates dataset=%s items=%s",
                    dataset_id,
                    len(cluster_items),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Cluster templates failed for %s: %s", dataset_id, exc)

    if orthogonal_theme and bool(config.get("research.orthogonal_templates", True)):
        try:
            from .orthogonal import build_orthogonal_items

            orthogonal_items = build_orthogonal_items(
                fields=inputs["fields"],
                settings=inputs["settings"],
                dataset_id=dataset_id,
                region=str(region),
                known_operators=inputs["known_operators"],
                operator_specs=inputs["operator_specs"],
                limit=int(config.get("research.orthogonal_template_limit", 10)),
                max_operators=int(config.get("research.generator_max_operators", 8)),
                max_fields=int(config.get("research.generator_max_fields", 3)),
            )
            if orthogonal_items:
                items = orthogonal_items + items
                logger.info(
                    "Orthogonal templates dataset=%s items=%s",
                    dataset_id,
                    len(orthogonal_items),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Orthogonal templates failed for %s: %s", dataset_id, exc)

    if bool(config.get("research.zero_field_enabled", True)) and not cluster_theme:
        try:
            main_fields = [
                field
                for field in inputs["fields"]
                if int(field.get("user_count") or 0) > 0
            ][:2] or inputs["fields"][:2]
            zero_fields = zero_usage_fields(
                config,
                dataset_id=dataset_id,
                region=region,
                delay=delay,
                universe=universe,
                limit=max(20, max_fields),
                min_coverage=float(
                    config.get("research.zero_field_min_coverage", 0.6)
                ),
            )
            zero_items = build_zero_field_items(
                main_fields=main_fields,
                zero_fields=zero_fields,
                settings=inputs["settings"],
                dataset_id=dataset_id,
                region=region,
                known_operators=inputs["known_operators"],
                operator_specs=inputs["operator_specs"],
                limit=int(config.get("research.zero_field_limit", 4)),
                max_operators=int(config.get("research.generator_max_operators", 8)),
                max_fields=int(config.get("research.generator_max_fields", 3)),
            )
            if zero_items:
                items = zero_items + items
                logger.info(
                    "Zero-field generator dataset=%s zero_fields=%s items=%s",
                    dataset_id,
                    len(zero_fields),
                    len(zero_items),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Zero-field generation failed for %s: %s", dataset_id, exc)

    if (
        bool(config.get("research.workshop_templates", True))
        and str(region or "").upper() != "ASI"
        and not cluster_theme
    ):
        try:
            workshop_items = build_workshop_items(
                fields=inputs["fields"],
                settings=inputs["settings"],
                dataset_id=dataset_id,
                region=region,
                known_operators=inputs["known_operators"],
                operator_specs=inputs["operator_specs"],
                limit=int(config.get("research.workshop_limit", 6)),
                max_operators=int(config.get("research.generator_max_operators", 8)),
                max_fields=int(config.get("research.generator_max_fields", 3)),
            )
            if workshop_items:
                items = workshop_items + items
                logger.info(
                    "Workshop templates dataset=%s items=%s", dataset_id, len(workshop_items)
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Workshop templates failed for %s: %s", dataset_id, exc)

    # Power Pool regions must respect the total-operator limit (including
    # repeats). The generic generator counts unique operators, so trade_when
    # nests can pass there and still be rejected by the scheduler; drop them
    # before they occupy the candidate buffer.
    region_upper = str(region or "").upper()
    pp_required = (
        region_upper == "GLB" and bool(config.get("research.glb_power_pool_only", True))
    ) or (
        region_upper == "ASI" and bool(config.get("research.asi_power_pool_only", True))
    )
    if pp_required and items:
        from .themes import power_pool_shape

        before = len(items)
        items = [
            item
            for item in items
            if power_pool_shape(
                str(item.get("expression") or ""),
                set(inputs["known_operators"]),
            )[0]
        ]
        if len(items) != before:
            logger.info(
                "PP shape filter dataset=%s kept=%s/%s",
                dataset_id,
                len(items),
                before,
            )

    # Final guard: only genuinely new expression/settings pairs are enqueued.
    # ``add_candidates`` would silently ignore duplicates, which used to make
    # the whole pipeline look idle.
    if not dry_run:
        items = filter_existing(config, items)
    items = items[:effective_limit]

    context = {
        "field_count": len(inputs["fields"]),
        "history_count": len(inputs["history"]),
        "seed_count": len(seed_expressions or []),
        "neutralization": inputs["neutralization"],
        "direction_id": direction.get("id"),
        "failure_counts": (inputs["feedback"] or {}).get("failure_counts") or {},
        "suggestions": (inputs["feedback"] or {}).get("suggestions") or [],
    }
    if dry_run or not items:
        if len(items) < effective_limit:
            logger.info(
                "Generator shortfall: dataset=%s requested=%s generated=%s diversity=%s",
                dataset_id,
                effective_limit,
                len(items),
                _diversity(items),
            )
        return {
            "dataset_id": dataset_id,
            "generated": len(items),
            "item_count": len(items),
            "requested": effective_limit,
            "shortfall": max(0, effective_limit - len(items)),
            "diversity": _diversity(items),
            "added": 0,
            "dry_run": bool(dry_run),
            "generators": list(dict.fromkeys(item["generator"] for item in items)),
            "context": context,
            "items": items[:50],
        }

    added = add_candidates(
        config,
        items,
        source="generator",
        direction_id=direction.get("id"),
        dataset_id=dataset_id,
        dataset_ids=[dataset_id],
        region=str(region or "USA").upper(),
        delay=int(delay),
        universe=universe,
        priority=int(config.get("research.generator_priority", 55)),
    )
    logger.info(
        "Generator enqueued dataset=%s region=%s universe=%s generated=%s added=%s generators=%s",
        dataset_id,
        region,
        universe,
        len(items),
        added,
        ",".join(dict.fromkeys(item["generator"] for item in items)),
    )
    return {
        "dataset_id": dataset_id,
        "generated": len(items),
        "item_count": len(items),
        "requested": effective_limit,
        "shortfall": max(0, effective_limit - len(items)),
        "diversity": _diversity(items),
        "added": added,
        "new_buffer": count_new(config),
        "generators": list(dict.fromkeys(item["generator"] for item in items)),
        "context": context,
        "items": items[:50],
    }


def generate_cross_dataset(
    config: Config,
    *,
    primary_dataset: str,
    secondary_dataset: str,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    limit: int = 12,
    seed: int = 0,
) -> dict[str, Any]:
    """Pair fields from two datasets that live in the same region/delay.

    Single-field transforms saturate quickly; cross-dataset spreads and
    time-series correlations are a cheaper source of differentiated signals.
    """
    if (config.data_dir / "PAUSED").exists():
        return {"added": 0, "generated": 0, "skipped": "paused"}
    if quota_feedback.hold_active(config):
        return {"added": 0, "generated": 0, "skipped": "quota_hold"}
    if not runtime_control.research_enabled(config):
        return {"added": 0, "generated": 0, "skipped": "research_disabled"}
    max_buffer = int(config.get("research.generator_max_new_buffer", 2000))
    if count_new(config) >= max_buffer:
        return {"added": 0, "generated": 0, "skipped": "candidate_buffer_full"}

    primary = build_generation_inputs(
        config,
        dataset_id=primary_dataset,
        region=region,
        delay=delay,
        universe=universe,
        max_fields=12,
    )
    secondary_fields = signal_fields(
        scan_fields(
            config,
            dataset_id=secondary_dataset,
            region=region,
            delay=delay,
            universe=universe,
            limit=12,
        )
    )
    first = [str(field["id"]) for field in primary["fields"][:3] if field.get("id")]
    second = [str(field["id"]) for field in secondary_fields[:3] if field.get("id")]
    windows = [
        int(value)
        for value in (config.get("research.generator_windows") or [5, 22])[:2]
    ]
    settings = primary["settings"]
    items: list[dict[str, Any]] = []
    for f1 in first:
        for f2 in second:
            expression = (
                f"group_neutralize(subtract(rank({f1}), rank({f2})), sector)"
            )
            items.append({"expression": expression, "settings": settings})
            items.append(
                {
                    "expression": (
                        f"divide(subtract(rank({f1}), rank({f2})), "
                        f"add(rank({f1}), rank({f2})))"
                    ),
                    "settings": settings,
                }
            )
            items.append(
                {
                    "expression": (
                        f"group_rank(divide(rank({f1}), add(rank({f2}), 0.01)), industry)"
                    ),
                    "settings": settings,
                }
            )
            for window in windows:
                items.append(
                    {"expression": f"ts_corr({f1}, {f2}, {window})", "settings": settings}
                )
                items.append(
                    {
                        "expression": f"ts_covariance({f1}, {f2}, {window})",
                        "settings": settings,
                    }
                )
    if not items:
        return {
            "added": 0,
            "generated": 0,
            "skipped": "no_fields",
            "primary": primary_dataset,
            "secondary": secondary_dataset,
        }
    # Cross-dataset expressions are deterministic too; pick the first ones that
    # have never been tried instead of resubmitting the same head every cycle.
    items = filter_existing(config, items)[: max(1, int(limit))]
    added = add_candidates(
        config,
        items,
        source="generator_cross",
        direction_id=(primary.get("direction") or {}).get("id"),
        dataset_id=primary_dataset,
        dataset_ids=[primary_dataset, secondary_dataset],
        region=str(region or "USA").upper(),
        delay=int(delay),
        universe=universe,
        priority=int(config.get("research.generator_priority", 55)) - 2,
    )
    logger.info(
        "Cross-dataset generator %s x %s region=%s generated=%s added=%s",
        primary_dataset,
        secondary_dataset,
        region,
        len(items),
        added,
    )
    return {
        "added": added,
        "generated": len(items),
        "primary": primary_dataset,
        "secondary": secondary_dataset,
        "region": region,
    }
