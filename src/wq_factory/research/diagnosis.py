"""Use the Evaluator agent to diagnose a specific alpha."""

from __future__ import annotations

from typing import Any

from ..agents.service import run_evaluator
from ..config import Config
from ..db.alphas import get_alpha
from ..db.checks import get_checks, get_correlations, get_latest_evaluation
from ..db.knowledge import add_lesson
from ..utils.json import dumps


def diagnose_alpha(config: Config, alpha_id: str, save: bool = False) -> dict[str, Any] | None:
    alpha = get_alpha(config, alpha_id)
    if not alpha:
        raise ValueError(f"Alpha not found: {alpha_id}")
    evaluation = get_latest_evaluation(config, alpha_id)
    if not evaluation:
        raise ValueError(f"Alpha has no evaluation: {alpha_id}")
    checks = get_checks(config, alpha_id)
    correlations = get_correlations(config, alpha_id)
    context = {
        "alpha": {
            "id": alpha.get("id"),
            "platform_alpha_id": alpha.get("platform_alpha_id"),
            "expression": alpha.get("expression"),
            "settings": alpha.get("settings_json"),
            "tier": alpha.get("tier"),
            "decision": alpha.get("decision"),
        },
        "evaluation": evaluation,
        "checks": checks,
        "correlations": correlations,
    }
    result = run_evaluator(config, context)
    if result and save:
        add_lesson(
            config,
            title=f"Diagnosis: {alpha.get('platform_alpha_id') or alpha_id}",
            description=dumps(result)[:4000],
            category="diagnosis",
            scope="alpha",
            scope_id=alpha_id,
            evidence={"alpha_id": alpha_id, "platform_alpha_id": alpha.get("platform_alpha_id")},
            remediation="; ".join(str(item) for item in (result.get("next_actions") or [])),
            confidence=float(result.get("confidence") or 0.5),
        )
    return result
