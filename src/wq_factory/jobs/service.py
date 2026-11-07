"""High-level simulation submission helpers."""

from __future__ import annotations

import hashlib
from typing import Any

from ..config import Config
from ..db.alphas import create_alpha, set_alpha_status
from ..expressions.arity import normalize_known_named_params
from ..expressions.hash import expression_hash
from ..utils.json import canonical_json
from .queue import JOB_SIMULATE_BATCH, JOB_SIMULATE_SINGLE, JobQueue
from ..platform.settings import merge_settings, python_settings

_COMPLETED = {"SIMULATED", "EVALUATED", "CANDIDATE", "SUBMITTED"}


def submit_expression(
    config: Config,
    expression: str,
    settings: dict[str, Any] | None = None,
    *,
    direction_id: str | None = None,
    hypothesis_id: str | None = None,
    parent_alpha_id: str | None = None,
    is_exploration: bool = False,
) -> tuple[str | None, dict[str, Any]]:
    resolved = merge_settings(config, settings)
    alpha = create_alpha(
        config,
        expression,
        resolved,
        direction_id=direction_id,
        hypothesis_id=hypothesis_id,
        parent_alpha_id=parent_alpha_id,
        is_exploration=is_exploration,
        status="QUEUED",
    )
    if alpha.get("status") in _COMPLETED or alpha.get("platform_alpha_id"):
        return None, alpha

    queue = JobQueue(config)
    key = "sim:" + expression_hash(expression, resolved)
    job_id = queue.enqueue(
        JOB_SIMULATE_SINGLE,
        {
            "alpha_id": alpha["id"],
            "expression": expression,
            "settings": resolved,
        },
        idempotency_key=key,
    )
    set_alpha_status(config, alpha["id"], "QUEUED")
    return job_id, alpha


def submit_python_alpha(
    config: Config,
    code: str,
    settings: dict[str, Any] | None = None,
    *,
    direction_id: str | None = None,
    hypothesis_id: str | None = None,
    parent_alpha_id: str | None = None,
    is_exploration: bool = False,
) -> tuple[str | None, dict[str, Any]]:
    """Create and enqueue a single Python-alpha simulation."""
    resolved = python_settings(merge_settings(config, {"language": "PYTHON", **(settings or {})}))
    alpha = create_alpha(
        config,
        code,
        resolved,
        direction_id=direction_id,
        hypothesis_id=hypothesis_id,
        parent_alpha_id=parent_alpha_id,
        is_exploration=is_exploration,
        status="QUEUED",
    )
    if alpha.get("status") in _COMPLETED or alpha.get("platform_alpha_id"):
        return None, alpha
    queue = JobQueue(config)
    key = "pysim:" + expression_hash("PYTHON\n" + code.strip(), resolved)
    job_id = queue.enqueue(
        JOB_SIMULATE_SINGLE,
        {
            "alpha_id": alpha["id"],
            "expression": code,
            "settings": resolved,
        },
        idempotency_key=key,
    )
    set_alpha_status(config, alpha["id"], "QUEUED")
    return job_id, alpha


def submit_batch(
    config: Config,
    expressions: list[str],
    settings: dict[str, Any] | None = None,
    *,
    direction_id: str | None = None,
    hypothesis_id: str | None = None,
    is_exploration: bool = False,
) -> tuple[str | None, list[dict[str, Any]]]:
    resolved = merge_settings(config, settings)
    alphas: list[dict[str, Any]] = []
    items: list[dict[str, str]] = []

    for expression in expressions:
        expression = normalize_known_named_params(expression)
        alpha = create_alpha(
            config,
            expression,
            resolved,
            direction_id=direction_id,
            hypothesis_id=hypothesis_id,
            is_exploration=is_exploration,
            status="QUEUED",
        )
        alphas.append(alpha)
        if alpha.get("status") not in _COMPLETED and not alpha.get("platform_alpha_id"):
            items.append({"alpha_id": alpha["id"], "expression": alpha["expression"]})

    if not items:
        return None, alphas

    # The platform rejects a multi-simulation with a single item. Use the
    # single-simulation endpoint for a one-item batch.
    if len(items) == 1:
        item = items[0]
        queue = JobQueue(config)
        job_id = queue.enqueue(
            JOB_SIMULATE_SINGLE,
            {
                "alpha_id": item["alpha_id"],
                "expression": item["expression"],
                "settings": resolved,
            },
            idempotency_key="sim:" + expression_hash(item["expression"], resolved),
        )
        set_alpha_status(config, item["alpha_id"], "QUEUED")
        return job_id, alphas

    digest = hashlib.sha256(
        canonical_json(
            {
                "settings": resolved,
                "items": [item["expression"] for item in items],
            }
        ).encode("utf-8")
    ).hexdigest()
    key = "sim-batch:" + digest
    queue = JobQueue(config)
    job_id = queue.enqueue(
        JOB_SIMULATE_BATCH,
        {"items": items, "settings": resolved},
        idempotency_key=key,
    )
    for item in items:
        set_alpha_status(config, item["alpha_id"], "QUEUED")
    return job_id, alphas
