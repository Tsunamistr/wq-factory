"""Deterministic quality scoring."""

from __future__ import annotations

from typing import Any

from ..config import Config


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def score_alpha(config: Config, is_metrics: dict[str, Any]) -> float:
    """A small, transparent score for ranking candidates.

    This is intentionally simple. It will be calibrated against out-of-sample
    results later; it is not used as a platform submission gate.
    """
    weights = config.get("scoring.weights", {}) or {}
    penalties = config.get("scoring.penalties", {}) or {}

    sharpe = float(is_metrics.get("sharpe") or 0.0)
    fitness = float(is_metrics.get("fitness") or 0.0)
    returns = float(is_metrics.get("returns") or 0.0)
    turnover = float(is_metrics.get("turnover") or 0.0)
    drawdown = float(is_metrics.get("drawdown") or 0.0)
    margin = float(is_metrics.get("margin") or 0.0)

    sharpe_score = _clamp(sharpe / 2.0, 0.0, 1.5)
    fitness_score = _clamp(fitness / 1.5, 0.0, 1.5)
    returns_score = _clamp(returns / 0.15)
    margin_score = _clamp(margin / 0.001)

    score = (
        float(weights.get("sharpe", 0.30)) * sharpe_score
        + float(weights.get("fitness", 0.25)) * fitness_score
        + float(weights.get("stability", 0.15)) * returns_score
        + float(weights.get("margin", 0.10)) * margin_score
    )

    turnover_penalty = float(penalties.get("turnover", 0.05)) * max(0.0, (turnover - 0.5) / 0.5)
    drawdown_penalty = float(penalties.get("drawdown", 0.05)) * max(0.0, (drawdown - 0.2) / 0.2)
    score -= turnover_penalty + drawdown_penalty

    return round(score, 6)
