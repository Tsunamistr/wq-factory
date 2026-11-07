"""Check and correlation persistence."""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..utils.json import dumps
from ..utils.time import utc_now_iso


def save_checks(
    config: Config,
    alpha_id: str,
    platform_alpha_id: str | None,
    region: str | None,
    checks: list[dict[str, Any]],
    checked_at: str | None = None,
) -> int:
    checked_at = checked_at or utc_now_iso()
    with transaction(config) as conn:
        for check in checks:
            conn.execute(
                """
                INSERT OR REPLACE INTO checks(
                    alpha_id, platform_alpha_id, region, source, name, result,
                    limit_value, actual_value, extra_json, checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    alpha_id,
                    platform_alpha_id,
                    region,
                    check.get("source", "platform_check"),
                    check.get("name", "UNKNOWN"),
                    check.get("result", "PENDING"),
                    str(check.get("limit")) if check.get("limit") is not None else None,
                    str(check.get("value")) if check.get("value") is not None else None,
                    dumps(check.get("extra", check)),
                    checked_at,
                ),
            )
    return len(checks)


def get_checks(config: Config, alpha_id: str) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT * FROM checks WHERE alpha_id = ? ORDER BY id ASC",
            (alpha_id,),
        ).fetchall()
        return [row_to_dict(row) for row in rows]


def save_correlation(
    config: Config,
    alpha_id: str,
    kind: str,
    summary: dict[str, Any],
    threshold: float,
) -> None:
    passed = summary.get("max") is not None and float(summary.get("max")) <= threshold
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO correlations(
                alpha_id, corr_type, max_value, min_value, threshold, passed,
                records_json, checked_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                alpha_id,
                kind,
                summary.get("max"),
                summary.get("min"),
                threshold,
                1 if passed else 0,
                dumps(summary.get("records", [])),
                utc_now_iso(),
            ),
        )


def get_correlations(config: Config, alpha_id: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT * FROM correlations WHERE alpha_id = ? ORDER BY id DESC",
            (alpha_id,),
        ).fetchall()
    for row in rows:
        kind = row["corr_type"]
        if kind not in result:
            result[kind] = row_to_dict(row) or {}
    return result


def get_latest_evaluation(config: Config, alpha_id: str) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT * FROM evaluations WHERE alpha_id = ? ORDER BY created_at DESC LIMIT 1",
            (alpha_id,),
        ).fetchone()
        return row_to_dict(row)


def save_evaluation(config: Config, evaluation: dict[str, Any]) -> None:
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO evaluations(
                id, alpha_id, hard_gate, tier, quality_score, sharpe, fitness,
                returns, turnover, drawdown, margin, checks_summary,
                robustness_json, overfit_score, diversity_json,
                theme_json, theme_multiplier, decision, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                evaluation["id"],
                evaluation["alpha_id"],
                evaluation["hard_gate"],
                evaluation.get("tier"),
                evaluation.get("quality_score"),
                evaluation.get("sharpe"),
                evaluation.get("fitness"),
                evaluation.get("returns"),
                evaluation.get("turnover"),
                evaluation.get("drawdown"),
                evaluation.get("margin"),
                dumps(evaluation.get("checks_summary", {})),
                dumps(evaluation.get("robustness", {})),
                evaluation.get("overfit_score"),
                dumps(evaluation.get("diversity", {})),
                dumps(evaluation.get("themes", [])),
                evaluation.get("theme_multiplier"),
                evaluation.get("decision"),
                evaluation.get("reason"),
                utc_now_iso(),
            ),
        )
