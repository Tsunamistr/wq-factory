"""High-level agent tasks used by the kernel."""

from __future__ import annotations

from typing import Any

from ..config import Config
from .runner import AgentRunner


def run_director(
    config: Config,
    context: dict[str, Any],
    *,
    timeout: int | None = None,
) -> dict[str, Any] | None:
    return AgentRunner(config).run("wq-director", context, timeout=timeout)


def run_scout(config: Config, context: dict[str, Any]) -> dict[str, Any] | None:
    return AgentRunner(config).run("wq-scout", context)


def run_explorer(config: Config, context: dict[str, Any]) -> dict[str, Any] | None:
    return AgentRunner(config).run("wq-explorer", context)


def run_hypothesis(config: Config, context: dict[str, Any]) -> dict[str, Any] | None:
    return AgentRunner(config).run("wq-hypothesis", context)


def run_engineer(config: Config, context: dict[str, Any]) -> dict[str, Any] | None:
    return AgentRunner(config).run("wq-engineer", context)


def run_template(config: Config, context: dict[str, Any]) -> dict[str, Any] | None:
    return AgentRunner(config).run("wq-template", context)


def run_idea_keywords(config: Config, context: dict[str, Any]) -> dict[str, Any] | None:
    return AgentRunner(config).run("wq-idea-keywords", context)


def run_evaluator(config: Config, context: dict[str, Any]) -> dict[str, Any] | None:
    return AgentRunner(config).run("wq-evaluator", context)


def run_auditor(config: Config, context: dict[str, Any]) -> dict[str, Any] | None:
    return AgentRunner(config).run("wq-auditor", context)


def run_curator(config: Config, context: dict[str, Any]) -> dict[str, Any] | None:
    return AgentRunner(config).run("wq-curator", context)


def engineer_expressions(config: Config, context: dict[str, Any]) -> list[str]:
    """Ask the Alpha Engineer for expressions, returning [] on failure."""
    result = run_engineer(config, context)
    if not result:
        return []
    expressions: list[str] = []
    for variant in result.get("variants") or []:
        expression = variant.get("expression") if isinstance(variant, dict) else None
        if expression:
            expressions.append(str(expression))
    return expressions
