"""Idea-first generation: idea -> dataset discovery -> template -> candidates.

This is the bridge between a researcher's natural-language idea and the
deterministic generator library:

1. discover platform datasets that can express the idea (or use provided ones);
2. ask the ``wq-template`` agent for a small set of parameterized templates;
3. expand each template deterministically with the dataset's real fields;
4. prune by diversity and enqueue through the normal candidate write path.

If the template agent is unavailable or returns nothing usable, the service
falls back to the fixed generator library with the idea as rationale, so the
call still produces research-conditioned candidates.
"""

from __future__ import annotations

import hashlib
from typing import Any, Sequence

from ..config import Config
from ..db.candidates import add_candidates, count_new
from ..logging import get_logger
from ..llm.schedule import llm_allowed
from ..policies import quota_feedback, runtime_control
from ..utils.json import canonical_json
from ..research.datasets import list_platform_datasets
from ..research.dataset_finder import discover_from_text, keywords_from_text
from ..research.idea_keywords import extract_search_keywords, has_cjk
from ..research.generators import generate, make_candidate, select_candidates
from ..research.generator_feedback import pattern_bonus, summary as generator_yield_summary
from ..research.idea_templates import (
    MAX_TEMPLATES,
    render_template,
    template_specs_from_idea,
)
from .generator_service import build_generation_inputs

logger = get_logger("research.idea_service")


def _seed(idea: str, dataset_id: str) -> int:
    digest = hashlib.sha1(f"{idea}:{dataset_id}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16)


def _diversity(items: Sequence[dict[str, Any]]) -> dict[str, int]:
    return {
        "fields": len({str(item.get("field_id") or "") for item in items if item.get("field_id")}),
        "patterns": len({str(item.get("pattern") or "") for item in items if item.get("pattern")}),
        "generators": len({str(item.get("generator") or "") for item in items if item.get("generator")}),
        "families": len({str(item.get("family") or "") for item in items if item.get("family")}),
    }


def _discover_datasets(
    config: Config,
    idea: str,
    *,
    region: str,
    delay: int,
    universe: str,
    dataset_limit: int,
) -> list[dict[str, Any]]:
    rows = discover_from_text(
        config,
        idea,
        region=region,
        delay=delay,
        universe=universe,
        limit=dataset_limit,
    )
    keywords = keywords_from_text(idea, max_keywords=3)
    if not keywords or has_cjk(idea):
        translated = extract_search_keywords(config, idea, max_keywords=4)
        if translated:
            keywords = translated
            rows = discover_from_text(
                config,
                " ".join(translated),
                region=region,
                delay=delay,
                universe=universe,
                limit=dataset_limit,
            )
    if rows:
        return rows
    # No field-level match: search the platform dataset catalog with the
    # idea's keywords, then rank the union by coverage/crowding.
    merged: dict[str, dict[str, Any]] = {}
    for keyword in (keywords or [])[:3]:
        for row in list_platform_datasets(
            config,
            region=region,
            delay=delay,
            universe=universe,
            search=keyword,
            limit=dataset_limit,
        ):
            merged[str(row["dataset_id"])] = row
    if merged:
        return sorted(merged.values(), key=lambda item: item["score"], reverse=True)[
            :dataset_limit
        ]
    return list_platform_datasets(
        config,
        region=region,
        delay=delay,
        universe=universe,
        limit=dataset_limit,
    )


def _render_spec(
    spec: dict[str, Any],
    *,
    inputs: dict[str, Any],
    dataset_id: str,
    idea: str,
    limit: int,
    config: Config,
    pattern_stats: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    rendered = render_template(
        spec["template"],
        spec["variables"],
        limit=max(1, int(limit)),
        seed=_seed(idea, dataset_id),
    )
    field_scores = {
        str(field.get("id")): float(field.get("score") or 0.0)
        for field in inputs["fields"]
    }
    dataset_fields = set(field_scores)
    history_families = {
        str(entry.get("family") or "")
        for entry in (inputs.get("history") or [])
        if entry.get("family")
    }
    yield_bonus = pattern_bonus(pattern_stats, spec["name"])
    pool: list[dict[str, Any]] = []
    for entry in rendered:
        parameters = entry.get("parameters") or {}
        field_id = str(parameters.get("field") or "")
        item = make_candidate(
            entry["expression"],
            settings=inputs["settings"],
            known_operators=inputs["known_operators"],
            dataset_fields=dataset_fields,
            operator_specs=inputs["operator_specs"],
            max_operators=int(config.get("research.generator_max_operators", 8)),
            max_fields=int(config.get("research.generator_max_fields", 3)),
            generator="idea_template",
            pattern=spec["name"],
            mechanism=spec["mechanism"],
            field_id=field_id,
            score=field_scores.get(field_id, 0.8) + 1.25 + yield_bonus,
            dataset_id=dataset_id,
            rationale=idea,
            priority=spec["priority"],
        )
        if item:
            if history_families and item["family"] in history_families:
                item["score"] = round(float(item["score"]) - 0.35, 4)
            pool.append(item)
    return pool


def _fill_diversity(
    config: Config,
    prepared: Sequence[dict[str, Any]],
    selected: list[dict[str, Any]],
    *,
    idea: str,
    max_new: int,
    generators: Sequence[str] | None,
    windows: Sequence[int] | None,
    extended_groups: bool | None,
    priority: int | None,
) -> list[dict[str, Any]]:
    """Reserve part of a bulk batch for fixed-generator families.

    A template agent often returns 2-3 structures; expanding only those can
    produce hundreds of candidates from 3-4 families. This pass uses the best
    template expressions as seeds and fills a minority of the batch with the
    fixed generators, which adds group/trade_when/pair families.
    """
    ratio = float(config.get("research.generator_bulk_fill_ratio", 0.25))
    fill_target = max(1, int(max_new * max(0.0, min(ratio, 0.6))))
    if fill_target >= max_new:
        fill_target = max(1, max_new // 4)
    seeds = [str(item["expression"]) for item in selected[:12]]
    fill_generators = list(generators) if generators else [
        "first_order",
        "first_order_param",
        "group",
        "trade_when",
        "pair",
    ]
    fill_pool: list[dict[str, Any]] = []
    for entry in prepared:
        inputs = entry.get("inputs") or {}
        if not inputs.get("fields"):
            continue
        items = generate(
            fields=inputs["fields"],
            seed_expressions=seeds,
            known_operators=inputs["known_operators"],
            operator_specs=inputs["operator_specs"],
            settings=inputs["settings"],
            region=str((inputs.get("settings") or {}).get("region") or "USA"),
            dataset_id=entry["dataset_id"],
            generators=fill_generators,
            rationale=idea,
            limit=max(2, fill_target * 2),
            pool_size=int(config.get("research.generator_pool_size", 600)),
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
            feedback=inputs.get("feedback"),
            history=inputs.get("history"),
            custom_priority=priority,
        )
        for item in items:
            item["source"] = "idea_fill"
        fill_pool.extend(items)
    if not fill_pool:
        return selected
    fill_selected = select_candidates(
        fill_pool,
        limit=fill_target,
        per_field=int(config.get("research.generator_per_field", 4)),
        per_family=int(config.get("research.generator_per_family", 3)),
        per_pattern=int(config.get("research.generator_per_pattern", 2)),
        per_generator=fill_target,
    )
    if not fill_selected:
        return selected
    keep = max(0, max_new - len(fill_selected))
    combined = list(selected[:keep]) + list(fill_selected)
    seen: set[tuple[str, str]] = set()
    output: list[dict[str, Any]] = []
    for item in combined:
        key = (item["expression"], canonical_json(item["settings"]))
        if key in seen:
            continue
        seen.add(key)
        output.append(item)
    return output[:max_new]


def generate_from_idea(
    config: Config,
    *,
    idea: str,
    dataset_ids: Sequence[str] | None = None,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    limit: int | None = None,
    max_fields: int = 30,
    dataset_limit: int | None = None,
    generators: Sequence[str] | None = None,
    seed_expressions: Sequence[str] | None = None,
    extended_groups: bool | None = None,
    windows: Sequence[int] | None = None,
    priority: int | None = None,
    dry_run: bool = False,
    no_llm: bool = False,
) -> dict[str, Any]:
    """Generate candidates from an idea, discovering platform datasets if needed."""
    idea = str(idea or "").strip()
    if not idea:
        return {"generated": 0, "added": 0, "skipped": "empty_idea", "items": []}
    buffer_remaining: int | None = None
    if not dry_run:
        if (config.data_dir / "PAUSED").exists():
            return {"generated": 0, "added": 0, "skipped": "paused", "items": []}
        if quota_feedback.hold_active(config) or runtime_control.is_hold(config):
            return {"generated": 0, "added": 0, "skipped": "quota_hold", "items": []}
        max_buffer = int(config.get("research.generator_max_new_buffer", 2000))
        current_new = count_new(config)
        if current_new >= max_buffer:
            return {
                "generated": 0,
                "added": 0,
                "skipped": "candidate_buffer_full",
                "new_buffer": current_new,
                "max_buffer": max_buffer,
                "items": [],
            }
        buffer_remaining = max(0, max_buffer - current_new)

    dataset_rows: list[dict[str, Any]] = []
    if dataset_ids:
        dataset_rows = [
            {"dataset_id": str(dataset_id), "name": str(dataset_id)}
            for dataset_id in dict.fromkeys(str(item) for item in dataset_ids if item)
        ]
    else:
        dataset_rows = _discover_datasets(
            config,
            idea,
            region=region,
            delay=delay,
            universe=universe,
            dataset_limit=max(
                1,
                int(
                    dataset_limit
                    if dataset_limit is not None
                    else config.get("research.idea_template_dataset_limit", 3)
                ),
            ),
        )
    if not dataset_rows:
        return {
            "idea": idea[:200],
            "generated": 0,
            "added": 0,
            "skipped": "no_datasets",
            "items": [],
        }

    effective_limit = int(
        limit if limit is not None else config.get("research.generator_default_limit", 8)
    )
    max_new = max(
        1,
        min(
            effective_limit,
            int(config.get("research.generator_max_batch", 1000)),
            buffer_remaining if buffer_remaining is not None else effective_limit,
        ),
    )
    use_llm = (
        not no_llm
        and bool(config.get("research.idea_template_enabled", True))
        and llm_allowed(config)
    )
    max_templates = int(config.get("research.idea_template_max", MAX_TEMPLATES))
    bulk = max_new > int(config.get("research.generator_bulk_threshold", 50))
    field_pool = (
        int(config.get("research.generator_idea_field_pool", 30))
        if bulk
        else 8
    )
    render_limit = min(
        max(max_new * 2, 120),
        int(config.get("research.generator_bulk_render_limit", 4000)),
    )
    pattern_stats: dict[str, dict[str, Any]] = {}
    try:
        pattern_stats = generator_yield_summary(config).get("by_pattern") or {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("Generator yield summary unavailable: %s", exc)

    prepared: list[dict[str, Any]] = []
    for row in dataset_rows:
        dataset_id = str(row.get("dataset_id") or "")
        if not dataset_id:
            continue
        try:
            inputs = build_generation_inputs(
                config,
                dataset_id=dataset_id,
                region=region,
                delay=delay,
                universe=universe,
                max_fields=max_fields,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Idea generation context failed for %s: %s", dataset_id, exc)
            prepared.append(
                {
                    "dataset_id": dataset_id,
                    "name": row.get("name"),
                    "pool": [],
                    "source": "idea_template",
                    "templates": [],
                    "inputs": {},
                    "skipped": str(exc),
                }
            )
            continue
        if not inputs["fields"]:
            prepared.append(
                {
                    "dataset_id": dataset_id,
                    "name": row.get("name"),
                    "pool": [],
                    "source": "idea_template",
                    "templates": [],
                    "inputs": inputs,
                    "skipped": "no_fields",
                }
            )
            continue

        specs: list[dict[str, Any]] = []
        if use_llm:
            specs = template_specs_from_idea(
                config,
                idea,
                dataset=row,
                fields=inputs["fields"],
                region=region,
                delay=delay,
                universe=universe,
                max_templates=max_templates,
                bulk=bulk,
                field_limit=field_pool,
                target_candidates=max_new,
            )

        pool: list[dict[str, Any]] = []
        for spec in specs:
            pool.extend(
                _render_spec(
                    spec,
                    inputs=inputs,
                    dataset_id=dataset_id,
                    idea=idea,
                    limit=render_limit,
                    config=config,
                    pattern_stats=pattern_stats,
                )
            )
        source = "idea_template"
        if pool:
            for item in pool:
                item["source"] = source
        else:
            # LLM unavailable or template unusable: keep the idea-conditioned
            # fixed generator path so the researcher still gets a batch.
            pool = generate(
                fields=inputs["fields"],
                seed_expressions=seed_expressions,
                known_operators=inputs["known_operators"],
                operator_specs=inputs["operator_specs"],
                settings=inputs["settings"],
                region=region,
                dataset_id=dataset_id,
                generators=generators,
                rationale=idea,
                limit=max_new,
                pool_size=int(config.get("research.generator_pool_size", 600)),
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
                custom_priority=priority,
            )
            source = "idea_fallback"
            for item in pool:
                item["source"] = source
        prepared.append(
            {
                "dataset_id": dataset_id,
                "name": row.get("name"),
                "pool": pool,
                "source": source,
                "templates": [
                    {"name": spec["name"], "mechanism": spec["mechanism"]}
                    for spec in specs
                ],
                "inputs": inputs,
                "skipped": "" if pool else "no_candidates",
            }
        )

    # Merge every dataset's pool, deduplicate, then prune once against the
    # global target. This keeps a 300-500 candidate request bounded instead of
    # enqueueing target_count per dataset.
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in prepared:
        for item in entry["pool"]:
            key = (item["expression"], canonical_json(item["settings"]))
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    if not merged:
        return {
            "idea": idea[:200],
            "region": region,
            "delay": delay,
            "universe": universe,
            "dry_run": bool(dry_run),
            "datasets": [
                {
                    "dataset_id": entry["dataset_id"],
                    "name": entry["name"],
                    "source": entry["source"],
                    "generated": 0,
                    "added": 0,
                    "templates": entry["templates"],
                    "skipped": entry.get("skipped") or "no_candidates",
                }
                for entry in prepared
            ],
            "generated": 0,
            "added": 0,
            "requested": max_new,
            "shortfall": max_new,
            "diversity": {"fields": 0, "patterns": 0, "generators": 0, "families": 0},
            "items": [],
        }

    selected = select_candidates(
        merged,
        limit=max_new,
        per_field=int(config.get("research.generator_per_field", 4)),
        per_family=int(config.get("research.generator_per_family", 3)),
        per_pattern=int(config.get("research.generator_per_pattern", 2)),
        per_generator=max_new,
    )
    selected_diversity = _diversity(selected)
    min_families = int(config.get("research.generator_bulk_min_families", 8))
    if bulk and (
        len(selected) < max_new or selected_diversity["families"] < min_families
    ):
        selected = _fill_diversity(
            config,
            prepared,
            selected,
            idea=idea,
            max_new=max_new,
            generators=generators,
            windows=windows,
            extended_groups=extended_groups,
            priority=priority,
        )
    if priority is not None:
        for item in selected:
            item["priority"] = int(priority)
    if len(selected) < max_new:
        logger.warning(
            "Idea bulk generation shortfall: requested=%s selected=%s diversity=%s",
            max_new,
            len(selected),
            _diversity(selected),
        )

    by_dataset: dict[str, list[dict[str, Any]]] = {}
    for item in selected:
        by_dataset.setdefault(str(item.get("dataset_id") or ""), []).append(item)

    dataset_results: list[dict[str, Any]] = []
    for entry in prepared:
        dataset_id = str(entry["dataset_id"])
        items = by_dataset.get(dataset_id, [])
        if not items:
            dataset_results.append(
                {
                    "dataset_id": dataset_id,
                    "name": entry["name"],
                    "source": entry["source"],
                    "generated": 0,
                    "added": 0,
                    "templates": entry["templates"],
                    "skipped": entry.get("skipped") or "pruned",
                }
            )
            continue
        added = 0
        dataset_source = entry["source"]
        sources = {str(item.get("source") or entry["source"]) for item in items}
        if sources == {"idea_template"}:
            dataset_source = "idea_template"
        elif "idea_template" in sources:
            dataset_source = "idea_mixed"
        elif "idea_fill" in sources:
            dataset_source = "idea_fill"
        else:
            dataset_source = "idea_fallback"
        if not dry_run:
            added = add_candidates(
                config,
                items,
                source=dataset_source,
                direction_id=(entry["inputs"].get("direction") or {}).get("id"),
                dataset_id=dataset_id,
                dataset_ids=[dataset_id],
                region=region,
                delay=int(delay),
                universe=universe,
                priority=int(config.get("research.generator_priority", 55)),
            )
            logger.info(
                "Idea generation enqueued dataset=%s region=%s generated=%s added=%s source=%s",
                dataset_id,
                region,
                len(items),
                added,
                dataset_source,
            )
        dataset_results.append(
            {
                "dataset_id": dataset_id,
                "name": entry["name"],
                "source": dataset_source,
                "generated": len(items),
                "added": added,
                "templates": entry["templates"],
            }
        )

    used_patterns = {
        str(template.get("name"))
        for entry in prepared
        for template in (entry.get("templates") or [])
        if template.get("name")
    }
    return {
        "idea": idea[:200],
        "region": region,
        "delay": delay,
        "universe": universe,
        "dry_run": bool(dry_run),
        "datasets": dataset_results,
        "generated": len(selected),
        "item_count": len(selected),
        "requested": max_new,
        "shortfall": max(0, max_new - len(selected)),
        "diversity": _diversity(selected),
        "template_yield": {
            name: pattern_stats[name]
            for name in used_patterns
            if name in pattern_stats
        },
        "added": sum(int(item.get("added") or 0) for item in dataset_results),
        "items": selected[:50],
    }
