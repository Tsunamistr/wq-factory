"""Theme calendar, matching and multiplier helpers.

BRAIN runs short themes (typically 1-4 weeks) for specific regions, delays,
neutralizations, universes or datasets. A matching alpha gets a multiplier on
its Quality Factor. Multiple themes combine as:

    sum(multipliers) - count(multipliers) + 1

The theme calendar changes often, so the curated list lives in
``config/themes.yaml`` and is easy to edit. Platform check results
(``MATCHES_THEMES``) remain the source of truth after simulation.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any

import yaml

from ..config import Config
from ..expressions.validate import identifiers
from ..logging import get_logger
from ..policies.pools import expression_fields

logger = get_logger("research.themes")


def themes_path(config: Config) -> Path:
    return config.root / "config" / "themes.yaml"


_THEME_TZ = ZoneInfo("America/New_York")


def _theme_today() -> date:
    """Theme dates are announced in US Eastern time."""
    return datetime.now(_THEME_TZ).date()


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value]
    return [str(value)]


def load_themes(config: Config) -> list[dict[str, Any]]:
    path = themes_path(config)
    if not path.exists():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Could not read theme calendar %s: %s", path, exc)
        return []
    themes = data.get("themes") if isinstance(data, dict) else data
    if not isinstance(themes, list):
        return []
    result: list[dict[str, Any]] = []
    for item in themes:
        if not isinstance(item, dict):
            continue
        theme = dict(item)
        theme["starts"] = _as_date(theme.get("starts"))
        theme["ends"] = _as_date(theme.get("ends"))
        result.append(theme)
    return result


def active_themes(
    config: Config,
    *,
    region: str | None = None,
    delay: int | None = None,
    on: date | datetime | str | None = None,
) -> list[dict[str, Any]]:
    today = _as_date(on) or _theme_today()
    themes = []
    for theme in load_themes(config):
        starts = theme.get("starts")
        ends = theme.get("ends")
        if starts and today < starts:
            continue
        if ends and today > ends:
            continue
        theme_region = str(theme.get("region") or "").upper()
        if region and theme_region and theme_region not in {"*", "ALL"}:
            if theme_region != str(region).upper():
                continue
        if delay is not None and theme.get("delay") is not None:
            try:
                if int(theme["delay"]) != int(delay):
                    continue
            except (TypeError, ValueError):
                pass
        themes.append(theme)
    themes.sort(key=lambda item: float(item.get("multiplier") or 0), reverse=True)
    return themes


def theme_datasets(
    theme: dict[str, Any], region: str | None = None
) -> list[str]:
    """Recommended datasets for a theme, narrowed to one region when known.

    A theme may ship a single flat ``recommended_datasets`` list or a per-region
    ``region_datasets`` map. When both exist the region-specific list wins for
    that region, so e.g. a USA alpha is never steered toward GLB datasets.
    """
    per_region = theme.get("region_datasets")
    if isinstance(per_region, dict) and region:
        for key, value in per_region.items():
            if str(key).upper() == str(region).upper():
                # An explicit empty list means "this region has no theme
                # datasets", not "fall back to the flat list".
                return _as_list(value)
    return _as_list(theme.get("recommended_datasets"))


def active_theme_datasets(
    config: Config, *, region: str | None = None, delay: int | None = None
) -> set[str]:
    """Datasets recommended by the currently active theme(s).

    ``active_themes`` already filters by today's date, so an expired campaign
    cannot leak its dataset list into the next theme. When a region is given,
    per-region recommendations are used instead of the flat list.
    """
    return {
        str(dataset)
        for theme in active_themes(config, region=region, delay=delay)
        for dataset in theme_datasets(theme, region)
        if dataset
    }


def theme_matches(
    theme: dict[str, Any],
    settings: dict[str, Any],
    dataset_id: str | None = None,
) -> bool:
    """Whether a local theme rule matches a simulation settings dict."""
    region = str(settings.get("region") or settings.get("Region") or "").upper()
    theme_region = str(theme.get("region") or "").upper()
    if theme_region and theme_region not in {"*", "ALL"} and theme_region != region:
        return False

    if theme.get("delay") is not None:
        try:
            if int(theme["delay"]) != int(settings.get("delay")):
                return False
        except (TypeError, ValueError):
            return False

    universes = _as_list(theme.get("universe"))
    if universes:
        universe = str(settings.get("universe") or "").upper()
        if universe and universe not in {item.upper() for item in universes}:
            return False

    neutralizations = _as_list(theme.get("neutralization"))
    if neutralizations:
        neutralization = str(settings.get("neutralization") or "").upper()
        if neutralization and neutralization not in {
            item.upper() for item in neutralizations
        }:
            return False

    required_datasets = _as_list(theme.get("required_datasets"))
    if required_datasets and dataset_id:
        if str(dataset_id) not in required_datasets:
            return False

    # Datasets the platform explicitly rules out of the theme.
    excluded_datasets = _as_list(theme.get("excluded_datasets"))
    if excluded_datasets and dataset_id:
        # `excluded_regions` narrows the dataset exclusion to those regions
        # only (e.g. GLB + techindi_model) instead of banning it everywhere.
        excluded_regions = {
            item.upper() for item in _as_list(theme.get("excluded_regions"))
        }
        if not excluded_regions or region in excluded_regions:
            if str(dataset_id) in excluded_datasets:
                return False

    return True


def matched_themes(
    config: Config,
    settings: dict[str, Any],
    dataset_id: str | None = None,
    *,
    include_power_pool: bool = False,
) -> list[dict[str, Any]]:
    matches = []
    for theme in active_themes(
        config,
        region=settings.get("region"),
        delay=settings.get("delay"),
    ):
        if theme.get("kind") == "power_pool" and not include_power_pool:
            # Power Pool eligibility is only known after simulation, so a
            # Power Pool theme must not boost a regular candidate's priority.
            continue
        if theme_matches(theme, settings, dataset_id):
            matches.append(theme)
    return matches


def combined_multiplier(themes: list[dict[str, Any]]) -> float:
    values = []
    for theme in themes:
        try:
            value = float(theme.get("multiplier"))
        except (TypeError, ValueError):
            continue
        if value > 0:
            values.append(value)
    if not values:
        return 1.0
    return sum(values) - len(values) + 1


def theme_priority_bonus(
    config: Config,
    settings: dict[str, Any],
    dataset_id: str | None = None,
) -> tuple[int, list[str]]:
    """Return a priority reduction (lower runs first) and theme names."""
    if not bool(config.get("research.theme_priority_enabled", True)):
        return 0, []
    matches = matched_themes(config, settings, dataset_id)
    if not matches:
        return 0, []
    multiplier = combined_multiplier(matches)
    if multiplier <= 1.0:
        return 0, []
    weight = float(config.get("research.theme_priority_weight", 15.0))
    maximum = int(config.get("research.theme_priority_max_bonus", 25))
    bonus = min(maximum, max(0, int(round((multiplier - 1.0) * weight))))
    return bonus, [str(theme.get("name") or theme.get("id")) for theme in matches]


def themed_neutralization(
    config: Config,
    region: str,
    delay: int,
    universe: str | None = None,
    current: str | None = None,
) -> str | None:
    """Best theme neutralization for a region/delay, if one is worth using."""
    if not bool(config.get("research.theme_neutralization_override", True)):
        return None
    minimum = float(config.get("research.theme_min_multiplier", 1.5))
    best: dict[str, Any] | None = None
    for theme in active_themes(config, region=region, delay=delay):
        if theme.get("kind") == "power_pool":
            continue
        universes = _as_list(theme.get("universe"))
        if universes and universe and str(universe).upper() not in {
            item.upper() for item in universes
        }:
            continue
        neutralizations = _as_list(theme.get("neutralization"))
        if not neutralizations:
            continue
        try:
            multiplier = float(theme.get("multiplier") or 1.0)
        except (TypeError, ValueError):
            continue
        if multiplier < minimum:
            continue
        if best is None or multiplier > float(best.get("multiplier") or 1.0):
            best = theme
    if not best:
        return None
    options = _as_list(best.get("neutralization"))
    if current and str(current).upper() in {item.upper() for item in options}:
        # The current neutralization already matches the theme.
        return None
    return options[0] if options else None


def themes_from_checks(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract the matched themes from a platform MATCHES_THEMES check."""
    best: list[dict[str, Any]] = []
    for check in checks or []:
        if str(check.get("name") or "") != "MATCHES_THEMES":
            continue
        if str(check.get("result") or "").upper() != "PASS":
            continue
        themes = check.get("themes") or []
        if isinstance(themes, list) and themes:
            best = [dict(item) for item in themes if isinstance(item, dict)]
            break
    return best


def theme_multiplier_from_checks(checks: list[dict[str, Any]]) -> float:
    for check in checks or []:
        if str(check.get("name") or "") != "MATCHES_THEMES":
            continue
        if str(check.get("result") or "").upper() != "PASS":
            continue
        try:
            return float(check.get("multiplier") or 1.0)
        except (TypeError, ValueError):
            continue
    return 1.0


def theme_context(
    config: Config,
    *,
    region: str,
    delay: int,
    universe: str | None = None,
    settings: dict[str, Any] | None = None,
    dataset_id: str | None = None,
    limit: int = 6,
) -> dict[str, Any]:
    """Compact theme guidance for research agent context."""
    themes = active_themes(config, region=region, delay=delay)
    rows = []
    for theme in themes[: max(1, limit)]:
        row = {
            "id": theme.get("id"),
            "name": theme.get("name"),
            "kind": theme.get("kind") or "regular",
            "region": theme.get("region"),
            "delay": theme.get("delay"),
            "neutralization": _as_list(theme.get("neutralization")),
            "universe": _as_list(theme.get("universe")),
            "multiplier": theme.get("multiplier"),
            "python_multiplier": theme.get("python_multiplier"),
            "starts": str(theme.get("starts") or ""),
            "ends": str(theme.get("ends") or ""),
            "requirements": theme.get("requirements"),
            "recommended_datasets": _as_list(theme.get("recommended_datasets"))[:10],
        }
        if settings is not None:
            row["matched"] = theme_matches(theme, settings, dataset_id)
        rows.append({key: value for key, value in row.items() if value not in (None, "", [])})
    matched = matched_themes(config, settings, dataset_id) if settings else []
    return {
        "themes": rows,
        "matched": [str(item.get("name") or item.get("id")) for item in matched],
        "combined_multiplier": combined_multiplier(matched) if matched else 1.0,
        "rule": "sum(multipliers) - count(multipliers) + 1; then multiply by Osmosis",
        "note": "Theme matches are confirmed by the platform MATCHES_THEMES check after simulation.",
    }


def power_pool_shape(
    expression: str, operator_names: set[str]
) -> tuple[bool, str]:
    """Check the expression-level Power Pool constraints before simulating.

    BRAIN's Power Pool eligibility is decided after simulation, but an
    expression with more than 3 unique data fields or 8 operators can never
    qualify. GLB candidates are only worth a simulation when they can match the
    Power Pool theme, so reject the impossible shapes up front.
    """
    import re

    fields = expression_fields(expression, operator_names)
    # The platform counts total operators including repeats, but does not
    # count ts_backfill / group_backfill toward the Power Pool limit.
    calls = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", expression or "")
    counted = [
        name
        for name in calls
        if name in operator_names and name not in {"ts_backfill", "group_backfill"}
    ]
    if len(fields) > 3:
        return False, f"{len(fields)} unique fields > 3"
    if len(counted) > 8:
        return False, f"{len(counted)} operators (incl. repeats) > 8"
    return True, ""
