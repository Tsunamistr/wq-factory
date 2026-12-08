"""SuperAlpha researcher: component analysis, LLM variants, and mutation fallback."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from ..agents.runner import AgentRunner
from ..config import Config
from ..expressions.arity import build_specs, validate_arity
from ..expressions.lint import lint_expression
from ..db.connection import connection, row_to_dict
from ..logging import get_logger
from ..platform.client import PlatformClient
from ..research.docs import search_documents
from ..research.papers import search_papers
from ..utils.json import dumps, loads
from .superalpha import list_components
from .superalpha_flow import COMBOS, SELECTIONS, _region_specs, generate_variants, variant_hash

logger = get_logger("research.superalpha_research")

NEUTRALIZATIONS = ("SECTOR", "STATISTICAL", "CROWDING", "SLOW_AND_FAST")
SUPER_COMBO_EXTRA = {
    "combo_a", "generate_stats", "self_corr", "alpha",
    # reduce_* is a SuperAlpha operator but the platform rejects it in the
    # combo field ("Input must be a single expression, not a set of
    # expressions"); every attempt failed, so proposals using it are refused
    # before they consume a simulation slot.
}

SUPER_UNIVERSES = {
    "TOP3000", "TOP2000", "TOP1000", "TOP500", "TOP200", "TOPSP500",
    "TOP2500", "TOP1200", "TOP800", "TOP400", "TOPCS1600",
    "MINVOL1M", "MINVOL10M", "TOPDIV3000", "TOP2000U", "TOP1600",
}
DECAYS = (6, 12)
TRUNCATIONS = (0.01, 0.05)
SELECTION_LIMITS = (10, 15, 20)


_SPECS_CACHE: dict[str, Any] = {}


def _operator_specs(config: Config):
    key = str(config.root)
    if key not in _SPECS_CACHE:
        try:
            _SPECS_CACHE[key] = build_specs(PlatformClient.from_config(config).get_operators())
        except Exception:  # noqa: BLE001
            _SPECS_CACHE[key] = {}
    return _SPECS_CACHE[key]


def _avg(values: list[float]) -> float | None:
    values = [value for value in values if value is not None]
    return round(sum(values) / len(values), 4) if values else None


def component_summary(config: Config) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = [
            row_to_dict(row)
            for row in conn.execute(
                "SELECT * FROM platform_alphas WHERE type = 'REGULAR' AND status = 'ACTIVE'"
            ).fetchall()
        ]
    groups: dict[tuple[str, int, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (str(row.get("region")), int(row.get("delay") or 1), str(row.get("universe")))
        groups.setdefault(key, []).append(row)
    summary = []
    for (region, delay, universe), items in groups.items():
        raw_items = [loads(item.get("raw_json"), {}) or {} for item in items]
        self_corr = [
            float(((raw.get("is") or {}).get("selfCorrelation") or 0.0))
            for raw in raw_items
            if (raw.get("is") or {}).get("selfCorrelation") is not None
        ]
        prod_corr = [
            float(((raw.get("is") or {}).get("prodCorrelation") or 0.0))
            for raw in raw_items
            if (raw.get("is") or {}).get("prodCorrelation") is not None
        ]
        categories: Counter[str] = Counter()
        neutralizations: Counter[str] = Counter()
        for item in items:
            try:
                for entry in json.loads(item.get("categories_json") or "[]"):
                    if isinstance(entry, dict):
                        categories.update([str(entry.get("name") or entry.get("id") or entry)])
                    else:
                        categories.update([str(entry)])
            except ValueError:
                pass
            neutralizations.update([str(item.get("neutralization") or "UNKNOWN")])
        top = sorted(items, key=lambda item: float(item.get("sharpe") or 0), reverse=True)[:10]
        summary.append(
            {
                "region": region,
                "delay": delay,
                "universe": universe,
                "components": len(items),
                "avg_sharpe": _avg([float(item.get("sharpe") or 0) for item in items]),
                "avg_fitness": _avg([float(item.get("fitness") or 0) for item in items]),
                "avg_turnover": _avg([float(item.get("turnover") or 0) for item in items]),
                "avg_self_correlation": _avg(self_corr),
                "avg_prod_correlation": _avg(prod_corr),
                "categories": dict(categories.most_common(8)),
                "neutralizations": dict(neutralizations.most_common(8)),
                "top_components": [
                    {
                        "id": item.get("id"),
                        "sharpe": item.get("sharpe"),
                        "fitness": item.get("fitness"),
                        "turnover": item.get("turnover"),
                        "neutralization": item.get("neutralization"),
                    }
                    for item in top
                ],
            }
        )
    summary.sort(key=lambda item: item["components"], reverse=True)
    return summary


def build_context(config: Config) -> dict[str, Any]:
    with connection(config) as conn:
        variants = [
            row_to_dict(row)
            for row in conn.execute(
                "SELECT id, region, universe, selection, combo, status, score, reason, "
                "rationale, expected FROM superalpha_variants "
                "ORDER BY updated_at DESC LIMIT 30"
            ).fetchall()
        ]
        existing = [
            row_to_dict(row)
            for row in conn.execute(
                "SELECT id, selection, combo, status, sharpe, fitness, turnover, submitted_at "
                "FROM superalphas ORDER BY updated_at DESC LIMIT 10"
            ).fetchall()
        ]
    docs = search_documents(config, "SuperAlpha selection combo", limit=5)
    try:
        papers = search_papers(
            config,
            "portfolio combination ensemble alpha correlation clustering",
            max_results=3,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("SuperAlpha paper search failed: %s", exc)
        papers = []
    return {
        "component_pool": component_summary(config),
        "recent_variants": variants,
        "existing_superalphas": existing,
        "platform_docs": docs,
        "papers": papers,
        "constraints": {
            "selection_limit_min": 10,
            "operator_budget": 8000,
            "max_concurrent": int(config.get("superalpha.max_concurrent", 3)),
            "daily_submission_max": int(config.get("superalpha.daily_max", 1)),
            "max_self_correlation": float(config.get("superalpha.max_self_correlation", 0.7)),
            "max_prod_correlation": float(config.get("superalpha.max_prod_correlation", 0.7)),
            "supported_universes": sorted(SUPER_UNIVERSES),
        },
    }


def _universe_size(universe: str) -> float | None:
    match = re.match(r"TOP(\d+)", str(universe or "").upper())
    if match:
        return float(match.group(1))
    if str(universe or "").upper().startswith("MINVOL"):
        return 1_000_000.0
    return None


def _parse_numeric_filters(selection: str) -> dict[str, tuple[str, float]]:
    filters: dict[str, tuple[str, float]] = {}
    for field in (
        "turnover",
        "prod_correlation",
        "self_correlation",
        "operator_count",
        "universe_size",
        "long_count",
        "short_count",
    ):
        match = re.search(rf"{field}\s*(<=|<|>=|>)\s*([0-9.]+)", selection)
        if match:
            filters[field] = (match.group(1), float(match.group(2)))
    return filters


def _selection_component_count(
    config: Config,
    region: str,
    delay: int,
    universe: str,
    selection: str,
) -> int:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT tags_json, categories_json, raw_json, neutralization, universe "
            "FROM platform_alphas "
            "WHERE type = 'REGULAR' AND status = 'ACTIVE' "
            "AND region = ? AND delay = ? AND universe = ?",
            (region, delay, universe),
        ).fetchall()
    classifications = re.findall(r'in\(\s*classifications\s*,\s*"([^"]+)"\s*\)', selection)
    tags = re.findall(r'in\(\s*tags\s*,\s*"([^"]+)"\s*\)', selection)
    neutralization_match = re.search(
        r"neutralization\s*(==|!=)\s*['\"]([^'\"]+)['\"]", selection
    )
    numeric = _parse_numeric_filters(selection)
    count = 0
    for row in rows:
        raw = loads(row["raw_json"], {}) or {}
        metrics = raw.get("is") or {}
        regular = raw.get("regular") or {}
        values = {
            "turnover": metrics.get("turnover"),
            "prod_correlation": metrics.get("prodCorrelation"),
            "self_correlation": metrics.get("selfCorrelation"),
            "operator_count": regular.get("operatorCount"),
            "universe_size": _universe_size(str(row["universe"] or "")),
            "long_count": metrics.get("longCount"),
            "short_count": metrics.get("shortCount"),
        }
        ok = True
        for field, (operator, threshold) in numeric.items():
            value = values.get(field)
            if value is None:
                continue
            try:
                value = float(value)
            except (TypeError, ValueError):
                ok = False
                break
            if operator == "<" and not value < threshold:
                ok = False
                break
            if operator == "<=" and not value <= threshold:
                ok = False
                break
            if operator == ">" and not value > threshold:
                ok = False
                break
            if operator == ">=" and not value >= threshold:
                ok = False
                break
        if not ok:
            continue
        if neutralization_match:
            operator, expected = neutralization_match.groups()
            current = str(
                row["neutralization"]
                or (raw.get("settings") or {}).get("neutralization")
                or ""
            ).upper()
            if operator == "==" and current != expected.upper():
                continue
            if operator == "!=" and current == expected.upper():
                continue
        if classifications:
            try:
                entries = json.loads(row["categories_json"] or "[]")
            except ValueError:
                entries = []
            text = " ".join(
                f"{entry.get('id', '')} {entry.get('name', '')}"
                for entry in entries
                if isinstance(entry, dict)
            ).lower()
            if not any(value.lower() in text for value in classifications):
                continue
        if tags:
            tag_text = str(row["tags_json"] or "").lower()
            if not any(value.lower() in tag_text for value in tags):
                continue
        count += 1
    return count


def _validate_variant(config: Config, raw: dict[str, Any], source: str) -> dict[str, Any] | None:
    region = str(raw.get("region") or "").upper()
    universe = str(raw.get("universe") or "").upper()
    selection = str(raw.get("selection") or "").strip()
    combo = str(raw.get("combo") or "").strip()
    if not region or not universe or not selection or not combo:
        return None
    if universe not in SUPER_UNIVERSES:
        return None
    delay = int(raw.get("delay") or 1)
    available = _selection_component_count(config, region, delay, universe, selection)
    min_components = int(config.get("superalpha.min_components", 10))
    if available < min_components:
        logger.info(
            "Rejecting SuperAlpha variant %s/%s: only %s components match filters",
            region,
            universe,
            available,
        )
        return None
    lint = lint_expression(selection)
    specs = _operator_specs(config)
    combo_lint = lint_expression(combo)
    combo_functions = set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", combo))
    if not combo_lint.ok or any(
        name not in specs and name not in SUPER_COMBO_EXTRA for name in combo_functions
    ):
        logger.info("Rejecting SuperAlpha combo %s: invalid syntax or operator", combo[:80])
        return None
    if not lint.ok or (specs and validate_arity(selection, specs)):
        logger.info(
            "Rejecting SuperAlpha selection %s: %s %s",
            selection[:80],
            lint.errors,
            validate_arity(selection, specs) if specs else [],
        )
        return None
    if len(list_components(config, region=region, delay=delay, universe=universe)) < 10:
        return None
    settings = raw.get("settings") or {}
    merged = {
        "instrumentType": "EQUITY",
        "region": region,
        "universe": universe,
        "delay": delay,
        "decay": int(settings.get("decay", 6)),
        "neutralization": str(settings.get("neutralization", "SECTOR")),
        "truncation": float(settings.get("truncation", 0.01)),
        "pasteurization": "ON",
        "unitHandling": "VERIFY",
        "nanHandling": "OFF",
        "selectionHandling": "POSITIVE",
        "selectionLimit": max(10, int(settings.get("selectionLimit", 12))),
        "maxTrade": "OFF",
        "maxPosition": "OFF",
        "language": "FASTEXPR",
        "visualization": False,
        "testPeriod": str(settings.get("testPeriod", "P2Y")),
        "componentActivation": str(settings.get("componentActivation", "IS")),
        "simulationMode": "FULL",
    }
    digest = variant_hash(region, delay, universe, selection, combo, merged)
    return {
        "id": f"SAV-{digest[:12]}",
        "hash": digest,
        "region": region,
        "delay": delay,
        "universe": universe,
        "selection": selection,
        "combo": combo,
        "settings": merged,
        "rationale": raw.get("rationale"),
        "expected": raw.get("expected"),
        "source": source,
    }


def _existing_hashes(config: Config) -> set[str]:
    with connection(config) as conn:
        return {
            str(row["hash"])
            for row in conn.execute("SELECT hash FROM superalpha_variants").fetchall()
            if row["hash"]
        }


def run_researcher(config: Config) -> list[dict[str, Any]]:
    if not bool(config.get("superalpha.researcher_enabled", True)):
        return []
    context = build_context(config)
    result = AgentRunner(config).run("wq-superalpha-researcher", context)
    if not result:
        return []
    existing = _existing_hashes(config)
    variants: list[dict[str, Any]] = []
    for raw in result.get("variants") or []:
        if not isinstance(raw, dict):
            continue
        variant = _validate_variant(config, raw, "researcher")
        if not variant or variant["hash"] in existing:
            continue
        existing.add(variant["hash"])
        variants.append(variant)
    logger.info("SuperAlpha researcher proposed %s new variants", len(variants))
    return variants


def mutate_variants(config: Config) -> list[dict[str, Any]]:
    with connection(config) as conn:
        bases = [
            row_to_dict(row)
            for row in conn.execute(
                "SELECT * FROM superalpha_variants "
                "WHERE status IN ('READY','REJECTED','SUBMITTED') "
                "ORDER BY score DESC, updated_at DESC LIMIT 6"
            ).fetchall()
        ]
    existing = _existing_hashes(config)
    variants: list[dict[str, Any]] = []
    region_specs = _region_specs(config)

    def add(
        region: str,
        delay: int,
        universe: str,
        selection: str,
        combo: str,
        settings: dict[str, Any],
        note: str,
        source: str,
    ) -> None:
        digest = variant_hash(region, delay, universe, selection, combo, settings)
        if digest in existing:
            return
        existing.add(digest)
        variants.append(
            {
                "id": f"SAV-{digest[:12]}",
                "hash": digest,
                "region": region,
                "delay": delay,
                "universe": universe,
                "selection": selection,
                "combo": combo,
                "settings": settings,
                "rationale": note,
                "expected": "Improve robustness or reduce correlation",
                "source": source,
            }
        )

    for base in bases:
        settings = loads(base.get("settings_json"), {}) or {}
        region = str(base.get("region"))
        delay = int(base.get("delay") or 1)
        universe = str(base.get("universe"))
        selection = str(base.get("selection"))
        combo = str(base.get("combo"))
        # Structural mutations first: new selection, new combo, new region.
        for alt in SELECTIONS[:4]:
            if alt == selection:
                continue
            add(
                region,
                delay,
                universe,
                alt,
                combo,
                dict(settings),
                f"Selection mutation of {base.get('id')}: {alt[:90]}",
                "selection_mutation",
            )
            if len(variants) >= 24:
                return variants
        for alt in COMBOS[:3]:
            if alt == combo:
                continue
            add(
                region,
                delay,
                universe,
                selection,
                alt,
                dict(settings),
                f"Combo mutation of {base.get('id')}: {alt[:90]}",
                "combo_mutation",
            )
            if len(variants) >= 24:
                return variants
        for spec in region_specs:
            if (spec["region"], spec["delay"], spec["universe"]) == (
                region,
                delay,
                universe,
            ):
                continue
            if (
                len(
                    list_components(
                        config,
                        region=spec["region"],
                        delay=spec["delay"],
                        universe=spec["universe"],
                    )
                )
                < int(config.get("superalpha.min_components", 10))
            ):
                continue
            mutated = dict(settings)
            mutated.update(
                {
                    "region": spec["region"],
                    "delay": spec["delay"],
                    "universe": spec["universe"],
                }
            )
            add(
                spec["region"],
                spec["delay"],
                spec["universe"],
                selection,
                combo,
                mutated,
                f"Region mutation of {base.get('id')}: {spec['region']}/{spec['universe']}",
                "region_mutation",
            )
            if len(variants) >= 24:
                return variants
        for neutralization in NEUTRALIZATIONS[:2]:
            mutated = dict(settings)
            mutated.update(
                {
                    "neutralization": neutralization,
                    "decay": DECAYS[0],
                    "truncation": TRUNCATIONS[0],
                    "selectionLimit": SELECTION_LIMITS[1],
                }
            )
            add(
                region,
                delay,
                universe,
                selection,
                combo,
                mutated,
                f"Parameter mutation of {base.get('id')}: {neutralization}",
                "mutation",
            )
            if len(variants) >= 24:
                return variants
    if not variants:
        variants = generate_variants(config)
    return variants


def generate_research_variants(config: Config) -> list[dict[str, Any]]:
    variants = run_researcher(config)
    if not variants:
        logger.info("SuperAlpha researcher returned nothing; using mutation fallback")
        variants = mutate_variants(config)
    if not variants:
        variants = generate_variants(config)
    return variants
