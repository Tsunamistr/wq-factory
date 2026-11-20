"""Zero-usage datafields: the "zero field 3x" playbook.

The platform rewards single-dataset Alphas that use at least one datafield with
a zero usage count, and a zero-count field is also a cheap source of orthogonal
information: it can gate, residualise or risk-control a proven main signal
without cloning an existing Alpha.

This module only builds and validates expressions; callers provide the fields.
"""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..expressions.arity import validate_arity
from ..expressions.lint import lint_expression
from ..expressions.validate import identifiers
from ..policies.pools import expression_fields
from ..research.fields import scan_fields
from ..research.history import expression_family


def zero_usage_fields(
    config: Config,
    *,
    dataset_id: str,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    limit: int = 40,
    min_coverage: float = 0.6,
) -> list[dict[str, Any]]:
    """Fields in the dataset that nobody has used in this configuration."""
    fields = scan_fields(
        config,
        dataset_id=dataset_id,
        region=region,
        delay=delay,
        universe=universe,
        limit=max(1, int(limit)),
    )
    return [
        field
        for field in fields
        if int(field.get("user_count") or 0) == 0
        and float(field.get("coverage") or 0) >= min_coverage
    ]


def _item(
    expression: str,
    *,
    settings: dict[str, Any],
    dataset_id: str,
    zero_field: str,
    main_field: str,
    generator: str,
    pattern: str,
    mechanism: str,
    known_operators: set[str],
    operator_specs: dict[str, Any] | None,
    max_operators: int = 8,
    max_fields: int = 3,
) -> dict[str, Any] | None:
    text = expression.strip()
    lint = lint_expression(text)
    if not lint.ok:
        return None
    operators = identifiers(text) & known_operators
    fields = expression_fields(text, known_operators)
    if len(operators) > max_operators or len(fields) > max_fields:
        return None
    if operator_specs:
        errors = validate_arity(text, operator_specs)
        if errors:
            return None
    return {
        "expression": text,
        "settings": dict(settings),
        "generator": generator,
        "pattern": pattern,
        "mechanism": mechanism,
        "dataset_id": dataset_id,
        "field_id": main_field,
        "family": expression_family(text, known_operators),
        "operators": len(operators),
        "fields": len(fields),
        "zero_fields": 1,
        "score": 0.62,
        "priority": 52,
        "hypothesis": (
            f"generator={generator}; pattern={pattern}; mechanism={mechanism}; "
            f"dataset={dataset_id}; field={main_field}; "
            f"zero_field={zero_field}; zero_fields=1"
        ),
    }


def build_zero_field_items(
    *,
    main_fields: list[dict[str, Any]],
    zero_fields: list[dict[str, Any]],
    settings: dict[str, Any],
    dataset_id: str,
    region: str,
    known_operators: set[str],
    operator_specs: dict[str, Any] | None,
    limit: int = 4,
    max_operators: int = 8,
    max_fields: int = 3,
) -> list[dict[str, Any]]:
    """Pair a proven main field with zero-usage gates/residuals.

    Mirrors the forum playbook: the main signal keeps its economic meaning and
    the zero field supplies short-term context, a participation filter or a
    risk control, so the result is novel but not a random expression.
    """
    mains = [str(field.get("id")) for field in main_fields if field.get("id")][:3]
    zeros = [str(field.get("id")) for field in zero_fields if field.get("id")][:4]
    if not mains or not zeros:
        return []

    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(
        expression: str,
        *,
        zero: str,
        main: str,
        generator: str,
        pattern: str,
        mechanism: str,
    ) -> None:
        if len(items) >= max(1, limit):
            return
        if expression in seen:
            return
        item = _item(
            expression,
            settings=settings,
            dataset_id=dataset_id,
            zero_field=zero,
            main_field=main,
            generator=generator,
            pattern=pattern,
            mechanism=mechanism,
            known_operators=known_operators,
            operator_specs=operator_specs,
            max_operators=max_operators,
            max_fields=max_fields,
        )
        if item is not None:
            seen.add(expression)
            items.append(item)

    for zero in zeros:
        for main in mains:
            add(
                f"trade_when(rank(ts_zscore({zero}, 20)) > 0.5, {main}, -1)",
                zero=zero,
                main=main,
                generator="zero_gate",
                pattern="trade_when",
                mechanism="zero-field participation filter",
            )
            add(
                f"ts_regression({main}, min({zero}, ts_mean({zero}, 5)), 63, lag=5, rettype=0)",
                zero=zero,
                main=main,
                generator="zero_residual",
                pattern="ts_regression",
                mechanism="residualise the main signal against the zero-field backdrop",
            )
            add(
                f"vector_neut({main}, rank(ts_mean({zero}, 63)))",
                zero=zero,
                main=main,
                generator="zero_neut",
                pattern="vector_neut",
                mechanism="orthogonalise the main signal to the zero field",
            )
            residual = (
                f"ts_regression({main}, min({zero}, ts_mean({zero}, 5)), "
                f"63, lag=5, rettype=0)"
            )
            add(
                f"max({residual}, ts_mean(min({residual}, 0), 32))",
                zero=zero,
                main=main,
                generator="zero_residual_floor",
                pattern="ts_regression+floor",
                mechanism="residualise against the zero field and floor the negative tail",
            )
            if len(items) >= max(1, limit):
                return items

    return items
