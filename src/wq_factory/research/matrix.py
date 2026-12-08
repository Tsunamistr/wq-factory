"""Dataset × region opportunity matrix.

Uses platform metadata (coverage, field count, alpha count, user count,
pyramid multiplier) to find under-explored but usable datasets/regions.
This is a deterministic scout; no simulations are consumed.
"""

from __future__ import annotations

import math
from typing import Any

from ..config import Config
from ..db.knowledge import add_idea
from ..logging import get_logger
from ..platform.client import PlatformClient
from .fields import scan_fields
from .themes import active_themes, theme_datasets

logger = get_logger("research.matrix")


def _options(client: PlatformClient) -> dict[str, Any]:
    data = client.get_platform_setting_options()
    return data.get("actions", {}).get("POST", {}).get("settings", {}).get("children", {})


def available_pairs(client: PlatformClient, regions: list[str] | None = None) -> list[dict[str, Any]]:
    options = _options(client)
    instrument = "EQUITY"
    region_choices = options.get("region", {}).get("choices", {}).get("instrumentType", {}).get(instrument, [])
    universe_choices = options.get("universe", {}).get("choices", {}).get("instrumentType", {}).get(instrument, {}).get("region", {})
    delay_choices = options.get("delay", {}).get("choices", {}).get("instrumentType", {}).get(instrument, {}).get("region", {})

    pairs = []
    for region_item in region_choices:
        region = str(region_item.get("value"))
        if region == "ALL" or (regions and region not in regions):
            continue
        universes = [str(item.get("value")) for item in universe_choices.get(region, [])]
        delays = [int(item.get("value")) for item in delay_choices.get(region, [])]
        for universe in universes[:1]:
            for delay in delays[:1]:
                pairs.append({"region": region, "universe": universe, "delay": delay})
    if regions:
        # Respect the caller's priority order (the direction's region first).
        order = {str(region).upper(): index for index, region in enumerate(regions)}
        pairs.sort(key=lambda pair: order.get(str(pair["region"]).upper(), 999))
    return pairs


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def opportunity_score(dataset: dict[str, Any]) -> float:
    coverage = _num(dataset.get("coverage"))
    date_coverage = _num(dataset.get("dateCoverage"))
    field_count = _num(dataset.get("fieldCount"))
    alpha_count = _num(dataset.get("alphaCount"))
    user_count = _num(dataset.get("userCount"))
    multiplier = _num(dataset.get("pyramidMultiplier"), 1.0)
    value_score = _num(dataset.get("valueScore"))

    score = (
        0.35 * min(coverage, 1.0)
        + 0.15 * min(date_coverage, 1.0)
        + 0.15 * min(field_count / 200.0, 1.0)
        + 0.15 * min(multiplier / 2.0, 1.0)
        + 0.10 * min(value_score / 5.0, 1.0)
        - 0.15 * min(math.log1p(alpha_count) / 12.0, 1.0)
        - 0.05 * min(math.log1p(user_count) / 10.0, 1.0)
    )
    return round(score, 4)


def scan(
    config: Config,
    *,
    regions: list[str] | None = None,
    max_pairs: int = 8,
    min_coverage: float = 0.5,
    max_alpha_count: int | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    client = PlatformClient.from_config(config)
    pairs = available_pairs(client, regions)[:max_pairs]
    preferred = {
        str(item) for item in (config.get("research.preferred_datasets") or [])
    }
    preferred_boost = float(config.get("research.preferred_dataset_boost", 0.5))
    theme_boost = float(config.get("research.theme_dataset_boost", 0.5))
    theme_boost_map: dict[tuple[str, int], dict[str, float]] = {}
    for pair in pairs:
        boosts: dict[str, float] = {}
        for theme in active_themes(config, region=pair["region"], delay=pair["delay"]):
            try:
                multiplier = max(1.0, float(theme.get("multiplier") or 1.0))
            except (TypeError, ValueError):
                multiplier = 1.0
            for dataset_id in theme_datasets(theme, pair["region"]):
                key = str(dataset_id)
                boosts[key] = max(boosts.get(key, 0.0), theme_boost * multiplier)
        theme_boost_map[(str(pair["region"]), int(pair["delay"]))] = boosts
    rows: list[dict[str, Any]] = []
    for pair in pairs:
        try:
            payload = client.get_datasets(
                instrument_type="EQUITY",
                region=pair["region"],
                delay=pair["delay"],
                universe=pair["universe"],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dataset scan failed for %s: %s", pair, exc)
            continue
        for dataset in payload.get("results") or []:
            coverage = _num(dataset.get("coverage"))
            alpha_count = int(_num(dataset.get("alphaCount")))
            if _num(dataset.get("fieldCount")) <= 0:
                continue
            if coverage < min_coverage:
                continue
            if max_alpha_count is not None and alpha_count > max_alpha_count:
                continue
            row = {
                "region": pair["region"],
                "delay": pair["delay"],
                "universe": pair["universe"],
                "dataset_id": dataset.get("id"),
                "name": dataset.get("name"),
                "category": (dataset.get("category") or {}).get("name"),
                "subcategory": (dataset.get("subcategory") or {}).get("name"),
                "coverage": coverage,
                "date_coverage": _num(dataset.get("dateCoverage")),
                "field_count": int(_num(dataset.get("fieldCount"))),
                "alpha_count": alpha_count,
                "user_count": int(_num(dataset.get("userCount"))),
                "pyramid_multiplier": _num(dataset.get("pyramidMultiplier"), 1.0),
                "value_score": _num(dataset.get("valueScore")),
                "score": opportunity_score(dataset)
                + (preferred_boost if str(dataset.get("id")) in preferred else 0.0)
                + theme_boost_map.get(
                    (str(pair["region"]), int(pair["delay"])), {}
                ).get(str(dataset.get("id")), 0.0),
                "research_papers": dataset.get("researchPapers") or [],
            }
            rows.append(row)
    rows.sort(key=lambda item: item["score"], reverse=True)
    return rows[:limit]


def dataset_available(
    config: Config,
    *,
    dataset_id: str,
    region: str,
    delay: int,
    universe: str,
) -> bool:
    """Authoritative cheap check that a dataset has usable fields here."""
    try:
        return bool(
            scan_fields(
                config,
                dataset_id=dataset_id,
                region=region,
                delay=delay,
                universe=universe,
                data_type="MATRIX",
                limit=1,
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Field availability check failed for %s/%s: %s", dataset_id, region, exc
        )
        return False


def save_as_ideas(config: Config, rows: list[dict[str, Any]], priority_start: int = 10) -> list[str]:
    idea_ids = []
    for index, row in enumerate(rows):
        title = f"{row['region']} D{row['delay']} {row['universe']} · {row['name']}"
        description = (
            f"Dataset {row['dataset_id']} opportunity score {row['score']}. "
            f"coverage={row['coverage']:.2f}, fields={row['field_count']}, "
            f"alphas={row['alpha_count']}, users={row['user_count']}, "
            f"pyramid_multiplier={row['pyramid_multiplier']}."
        )
        idea_ids.append(
            add_idea(
                config,
                title=title[:200],
                description=description,
                scope="dataset_matrix",
                scope_id=f"{row['region']}:{row['dataset_id']}:{row['universe']}",
                rationale="Under-explored dataset/region opportunity from platform metadata.",
                priority=priority_start + index,
                evidence={
                    "dataset_id": row["dataset_id"],
                    "region": row["region"],
                    "delay": row["delay"],
                    "universe": row["universe"],
                    "score": row["score"],
                    "research_papers": row["research_papers"],
                    "source": "platform data-sets",
                },
            )
        )
    return idea_ids
