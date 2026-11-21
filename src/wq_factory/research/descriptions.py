"""Platform-accurate Alpha descriptions.

The platform wants three labelled sections for a Power Pool Alpha:

    Idea: ...
    Rationale for data used: ...
    Rationale for operators used: ...

and the example in the platform documentation explains each data field and each
operator with its real description. This module fetches those descriptions from
the platform (cached) and builds the text with the template in
``policies.pools.description_template``.
"""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..platform.client import PlatformClient
from ..policies.pools import (
    description_template,
    expression_fields,
    validate_power_pool_description,
)

_FIELD_CACHE: dict[tuple[str, int, str, str], str] = {}
_OPERATOR_CACHE: dict[str, dict[str, str]] = {}


def operator_definitions(client: PlatformClient) -> dict[str, str]:
    key = "operators"
    if key not in _OPERATOR_CACHE:
        try:
            _OPERATOR_CACHE[key] = {
                str(item.get("name")): str(
                    item.get("description") or item.get("definition") or ""
                ).strip()
                for item in client.get_operators()
                if item.get("name")
            }
        except Exception:  # noqa: BLE001
            _OPERATOR_CACHE[key] = {}
    return _OPERATOR_CACHE[key]


def field_descriptions(
    client: PlatformClient,
    fields: list[str],
    settings: dict[str, Any],
) -> dict[str, str]:
    region = str(settings.get("region") or "USA").upper()
    try:
        delay = int(settings.get("delay") or 1)
    except (TypeError, ValueError):
        delay = 1
    universe = str(settings.get("universe") or "TOP3000").upper()
    result: dict[str, str] = {}
    for field in fields:
        key = (region, delay, universe, field)
        if key in _FIELD_CACHE:
            result[field] = _FIELD_CACHE[key]
            continue
        description = ""
        try:
            payload = client.get_datafields(
                region=region,
                delay=delay,
                universe=universe,
                search=field,
                limit=10,
            )
            for item in payload.get("results") or []:
                if str(item.get("id")) == field:
                    description = str(item.get("description") or "").strip()
                    break
        except Exception:  # noqa: BLE001
            description = ""
        _FIELD_CACHE[key] = description
        result[field] = description
    return result


def build_description(
    config: Config,
    *,
    expression: str,
    settings: dict[str, Any],
    hypothesis: str | None = None,
    evaluation: dict[str, Any] | None = None,
    client: PlatformClient | None = None,
) -> str:
    """Build a description that follows the platform's PP template."""
    client = client or PlatformClient.from_config(config)
    operators = operator_definitions(client)
    fields = sorted(expression_fields(expression, set(operators)))
    descriptions = field_descriptions(client, fields, settings)
    return description_template(
        expression=expression,
        evaluation=evaluation,
        alpha_details={"regular": {"code": expression}},
        operator_names=set(operators),
        hypothesis=hypothesis,
        field_descriptions=descriptions,
        operator_definitions=operators,
        force=True,
    )


def is_compliant(text: str) -> bool:
    return not validate_power_pool_description(text)
