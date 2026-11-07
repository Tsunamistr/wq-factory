"""LLM-assisted Python alpha generation with local validation."""

from __future__ import annotations

from typing import Any

from ..agents.runner import AgentRunner
from ..config import Config
from ..logging import get_logger
from .templates import BASE_TEMPLATE, RULES
from .validate import validate_python_alpha

logger = get_logger("python_alphas.generator")


def generate_python_alpha(
    config: Config,
    *,
    idea: str,
    fields: list[dict[str, Any]] | None = None,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    source_expression: str | None = None,
    extra_context: dict[str, Any] | None = None,
    max_attempts: int = 2,
) -> dict[str, Any]:
    """Ask the Python engineer for a complete @alpha module and validate it."""
    context: dict[str, Any] = {
        "task": "Write a complete BRAIN Python alpha module.",
        "idea": idea,
        "region": region,
        "delay": delay,
        "universe": universe,
        "source_fast_expression": source_expression,
        "fields": fields or [],
        "template": BASE_TEMPLATE,
        "rules": RULES,
        "output_schema": {
            "code": "complete Python module as a JSON string with \\n newlines",
            "fields": ["MATRIX data fields used in @alpha(data=...)"],
            "lookback": "integer, <= 115; use 0 when store carries all history",
            "notes": "short explanation and any operator approximations",
        },
    }
    if extra_context:
        context.update(extra_context)

    runner = AgentRunner(config)
    previous_code: str | None = None
    validation: dict[str, Any] = {}
    for attempt in range(1, max_attempts + 1):
        if previous_code:
            context["previous_code"] = previous_code
            context["validation_errors"] = validation.get("errors") or []
            context["attempt"] = attempt
        result = runner.run("wq-python-engineer", context)
        if not result:
            return {
                "ok": False,
                "errors": ["python engineer returned no JSON"],
                "attempts": attempt,
            }
        code = str(result.get("code") or result.get("python_code") or "").strip()
        if not code:
            validation = {"ok": False, "errors": ["agent returned empty code"]}
            continue
        lookback = result.get("lookback")
        try:
            lookback = int(lookback) if lookback is not None else None
        except (TypeError, ValueError):
            lookback = None
        validation = validate_python_alpha(code, lookback=lookback, run_smoke=True)
        if validation.get("ok"):
            suggested = int(validation.get("suggested_lookback") or 0)
            effective_lookback = max(int(lookback or 0), suggested)
            return {
                "ok": True,
                "code": code,
                "fields": validation.get("fields") or result.get("fields") or [],
                "lookback": effective_lookback,
                "validation": validation,
                "notes": result.get("notes"),
                "attempts": attempt,
            }
        previous_code = code
        logger.warning(
            "Python alpha validation failed on attempt %s: %s",
            attempt,
            validation.get("errors"),
        )
    return {
        "ok": False,
        "errors": validation.get("errors") or ["validation failed"],
        "validation": validation,
        "attempts": max_attempts,
    }
