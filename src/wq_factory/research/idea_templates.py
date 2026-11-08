"""Compile a researcher's natural-language idea into a parameterized template.

The researcher supplies an idea (and optionally a dataset).  A small LLM agent
returns one or more single-line FASTEXPR templates with ``{placeholder}``
variables.  The deterministic renderer then expands the cartesian product and
hands the candidates to the normal generator prune/enqueue path.

This keeps the LLM on the part it is good at (mechanism -> template shape) and
keeps the combinatorial expansion deterministic, bounded and auditable.
"""

from __future__ import annotations

import itertools
import random
import re
from typing import Any, Sequence

from ..config import Config
from ..expressions.lint import lint_expression
from ..logging import get_logger
from ..research.operators import COMMON_OPERATORS
from .generators import COMMON_GROUPS, WINDOWS

logger = get_logger("research.idea_templates")

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_VALID_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_TEMPLATES = 3
MAX_VALUES_PER_VARIABLE = 20
MAX_RENDERED = 20000

# When a bulk request needs hundreds of candidates, small LLM variable lists
# are widened with safe platform values.  The values only fill placeholders the
# LLM already chose; no new template structure is invented.
BULK_VARIABLE_DEFAULTS: dict[str, list[str]] = {
    "window": ["20", "60", "120", "240"],
    "backfill": ["60", "120", "240"],
    "lookback": ["60", "120", "240"],
    "group": ["industry", "sector", "subindustry"],
    "ts_op": ["ts_zscore", "ts_rank", "ts_delta"],
    "outer_ts": ["ts_zscore", "ts_rank", "ts_mean"],
    "group_op": ["group_rank", "group_zscore", "group_neutralize"],
    "compare": ["subtract", "vector_neut"],
    "vec_op": ["vec_avg", "vec_sum"],
    "group_stats": ["group_mean", "group_max", "group_min"],
}


def template_placeholders(template: str) -> list[str]:
    seen: list[str] = []
    for match in _PLACEHOLDER.finditer(str(template or "")):
        name = match.group(1)
        if name not in seen:
            seen.append(name)
    return seen


def _normalise_values(values: Any) -> list[Any]:
    if not isinstance(values, (list, tuple)):
        values = [values]
    result: list[Any] = []
    for value in values:
        if isinstance(value, (int, float)):
            text = f"{value:g}" if isinstance(value, float) else str(value)
        else:
            text = str(value or "").strip()
        if text and text not in result:
            result.append(text)
        if len(result) >= MAX_VALUES_PER_VARIABLE:
            break
    return result


def normalise_spec(
    spec: dict[str, Any],
    *,
    fields: Sequence[dict[str, Any]],
    field_limit: int = 8,
    bulk: bool = False,
) -> dict[str, Any] | None:
    """Validate one LLM template spec and resolve its field pool."""
    template = str(spec.get("template") or "").strip()
    if not template or "\n" in template or ";" in template:
        return None
    placeholders = template_placeholders(template)
    if not placeholders or "field" not in placeholders:
        return None
    if len(placeholders) > 6:
        return None
    if not lint_expression(template.replace("{field}", "f").replace("{field2}", "f2")).ok:
        # Lint on a placeholder-substituted skeleton catches unbalanced
        # parentheses before the cartesian product is built.
        return None

    variables: dict[str, list[Any]] = {}
    raw_variables = spec.get("variables") or {}
    if not isinstance(raw_variables, dict):
        return None
    for name, values in raw_variables.items():
        if not _VALID_NAME.match(str(name)):
            return None
        normalised = _normalise_values(values)
        if normalised:
            variables[str(name)] = normalised

    field_ids = [str(field.get("id")) for field in fields if field.get("id")]
    if not field_ids:
        return None
    variables["field"] = field_ids[: max(1, int(field_limit))]
    if "field2" in placeholders:
        variables["field2"] = field_ids[1:] or field_ids
    for name in placeholders:
        if name not in variables:
            return None
        if bulk:
            defaults = BULK_VARIABLE_DEFAULTS.get(name)
            if defaults:
                merged = list(variables[name])
                for value in defaults:
                    if value not in merged:
                        merged.append(value)
                variables[name] = merged[:MAX_VALUES_PER_VARIABLE]

    product_size = 1
    for name in placeholders:
        product_size *= max(1, len(variables[name]))
    if product_size <= 0 or product_size > MAX_RENDERED * 4:
        return None

    name = str(spec.get("name") or spec.get("mechanism") or "idea_template").strip()
    name = re.sub(r"[^A-Za-z0-9_]+", "_", name)[:60] or "idea_template"
    return {
        "name": name,
        "mechanism": str(spec.get("mechanism") or "idea")[:200],
        "template": template,
        "variables": {key: variables[key] for key in placeholders},
        "priority": int(spec.get("priority") or 45),
        "product_size": product_size,
    }


def render_template(
    template: str,
    variables: dict[str, Sequence[Any]],
    *,
    limit: int = 200,
    seed: int = 0,
) -> list[dict[str, Any]]:
    """Expand a template with a deterministic shuffled cartesian product."""
    placeholders = template_placeholders(template)
    if not placeholders:
        return []
    values = [list(variables.get(name) or []) for name in placeholders]
    if any(not items for items in values):
        return []
    total = 1
    for items in values:
        total *= len(items)
    if total > MAX_RENDERED * 4:
        return []
    combinations = list(itertools.product(*values))
    random.Random(seed).shuffle(combinations)
    rendered: list[dict[str, Any]] = []
    for combination in combinations[: max(1, int(limit))]:
        parameters = dict(zip(placeholders, combination))
        try:
            expression = template.format(**parameters)
        except (KeyError, ValueError):
            continue
        rendered.append({"expression": expression, "parameters": parameters})
    return rendered


def template_specs_from_idea(
    config: Config,
    idea: str,
    *,
    dataset: dict[str, Any],
    fields: Sequence[dict[str, Any]],
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    max_templates: int = MAX_TEMPLATES,
    bulk: bool = False,
    field_limit: int = 8,
    target_candidates: int = 8,
) -> list[dict[str, Any]]:
    """Ask the template agent for specs, then validate them locally."""
    from ..agents.service import run_template

    field_cards = [
        {
            "id": field.get("id"),
            "type": field.get("type"),
            "description": str(field.get("description") or "")[:160],
            "score": field.get("score"),
        }
        for field in list(fields)[:30]
    ]
    payload = {
        "idea": str(idea or "")[:2000],
        "dataset": {
            "dataset_id": dataset.get("dataset_id") or dataset.get("id"),
            "name": dataset.get("name"),
            "category": dataset.get("category"),
            "subcategory": dataset.get("subcategory"),
        },
        "region": region,
        "delay": delay,
        "universe": universe,
        "fields": field_cards,
        "operators": list(COMMON_OPERATORS),
        "groups": list(COMMON_GROUPS),
        "windows": list(WINDOWS),
        "max_templates": max(1, min(int(max_templates), MAX_TEMPLATES)),
        "target_candidates": max(1, int(target_candidates)),
        "template_syntax": "{placeholder}",
    }
    try:
        result = run_template(config, payload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Template agent failed: %s", exc)
        return []
    if not result:
        return []
    specs: list[dict[str, Any]] = []
    for raw in (result.get("templates") or [])[:MAX_TEMPLATES]:
        if not isinstance(raw, dict):
            continue
        spec = normalise_spec(
            raw,
            fields=fields,
            field_limit=field_limit,
            bulk=bulk,
        )
        if spec:
            specs.append(spec)
    return specs
