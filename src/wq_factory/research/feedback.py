"""Structured feedback from backtest/check results.

This is the bridge between "we ran a lot of simulations" and "here is what
the next hypothesis/expression should do differently".
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict


def _suggestions(failure_counts: dict[str, int], metrics: dict[str, float]) -> list[str]:
    if int(metrics.get("evaluated", 0) or 0) == 0:
        return ["暂无足够回测反馈；先跑一小批样本，再根据 failure_counts 迭代。"]
    suggestions: list[str] = []
    top = set(failure_counts)
    if "LOW_SHARPE" in top:
        suggestions.append("信号强度不足：换字段族、拉长 horizon，或先做横截面 rank/group 处理。")
    if "LOW_FITNESS" in top:
        suggestions.append("Fitness 不足：降低换手、提高 margin，或减少过度复杂的组合。")
    if "HIGH_TURNOVER" in top:
        suggestions.append("换手过高：加 decay、用更长窗口、用 ts_mean/ts_decay_linear 平滑。")
    if "LOW_SUB_UNIVERSE_SHARPE" in top:
        suggestions.append("子宇宙不稳：避免 size/liquidity 暴露，检查 TOP1000/TOP500 表现。")
    if "CONCENTRATED_WEIGHT" in top:
        suggestions.append("权重集中：末端加 rank / group_neutralize / truncate，避免少数股票主导。")
    if "PROD_CORRELATION" in top:
        suggestions.append("与生产 Alpha 太像：换数据集/正交化，或改到不同 region/universe。")
    if "LOW_2Y_SHARPE" in top:
        suggestions.append("近期失效：检查 regime 依赖，缩短样本或做滚动稳健性测试。")
    if metrics.get("avg_turnover", 0) > 0.7:
        suggestions.append("整体换手偏高：下一轮优先低换手结构。")
    if metrics.get("avg_sharpe", 0) < 1.0:
        suggestions.append("整体 Sharpe 偏低：不要在同一字段族继续扫窗口，换信息源。")
    if float(metrics.get("min_sharpe") or 0.0) <= -1.0:
        suggestions.append(
            "有一批强负 Sharpe：多数情况是信号方向反了，先在表达式最前面加一个负号"
            "（`-(...)`）再回测，Sharpe/Fitness 往往直接翻正；确认翻转后的经济逻辑仍然成立。"
        )
    return suggestions


def dataset_feedback(config: Config, dataset_id: str, limit: int = 50) -> dict[str, Any]:
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT c.expression, c.status AS candidate_status, c.alpha_id,
                   a.tier, a.quality_score, a.decision_reason,
                   e.sharpe, e.fitness, e.turnover, e.margin, e.drawdown
            FROM expression_candidates c
            LEFT JOIN alphas a ON a.id = c.alpha_id
            LEFT JOIN evaluations e ON e.alpha_id = a.id
            WHERE c.dataset_id = ?
            ORDER BY c.created_at DESC
            LIMIT ?
            """,
            (dataset_id, limit),
        ).fetchall()
        candidates = [row_to_dict(row) for row in rows]

        alpha_ids = [row["alpha_id"] for row in candidates if row.get("alpha_id")]
        failure_counts: Counter[str] = Counter()
        if alpha_ids:
            placeholders = ",".join("?" for _ in alpha_ids)
            check_rows = conn.execute(
                f"SELECT name, COUNT(*) AS n FROM checks WHERE alpha_id IN ({placeholders}) "
                f"AND result IN ('FAIL','ERROR') GROUP BY name ORDER BY n DESC",
                alpha_ids,
            ).fetchall()
            failure_counts = Counter({row["name"]: int(row["n"]) for row in check_rows})

    evaluated = [row for row in candidates if row.get("tier")]
    metrics = {
        "count": len(candidates),
        "evaluated": len(evaluated),
        "avg_sharpe": round(sum(float(row.get("sharpe") or 0) for row in evaluated) / len(evaluated), 3) if evaluated else 0.0,
        "avg_fitness": round(sum(float(row.get("fitness") or 0) for row in evaluated) / len(evaluated), 3) if evaluated else 0.0,
        "avg_turnover": round(sum(float(row.get("turnover") or 0) for row in evaluated) / len(evaluated), 3) if evaluated else 0.0,
        "max_sharpe": round(max(float(row.get("sharpe") or 0) for row in evaluated), 3) if evaluated else 0.0,
        "min_sharpe": round(min(float(row.get("sharpe") or 0) for row in evaluated), 3) if evaluated else 0.0,
        "max_fitness": round(max(float(row.get("fitness") or 0) for row in evaluated), 3) if evaluated else 0.0,
        "max_turnover": round(max(float(row.get("turnover") or 0) for row in evaluated), 3) if evaluated else 0.0,
    }
    best = sorted(
        [row for row in evaluated if row.get("quality_score") is not None],
        key=lambda row: float(row.get("quality_score") or 0),
        reverse=True,
    )[:5]
    return {
        "dataset_id": dataset_id,
        "metrics": metrics,
        "failure_counts": dict(failure_counts),
        "best": [
            {
                "expression": row.get("expression"),
                "tier": row.get("tier"),
                "sharpe": row.get("sharpe"),
                "fitness": row.get("fitness"),
                "turnover": row.get("turnover"),
                "reason": row.get("decision_reason"),
            }
            for row in best
        ],
        "recent": [
            {
                "expression": row.get("expression"),
                "tier": row.get("tier"),
                "sharpe": row.get("sharpe"),
                "fitness": row.get("fitness"),
                "reason": row.get("decision_reason"),
            }
            for row in evaluated[:8]
        ],
        "suggestions": _suggestions(dict(failure_counts), metrics),
    }


def exploration_feedback(config: Config, limit: int = 20) -> dict[str, Any]:
    """Summarize how earlier Explorer proposals actually performed."""
    from ..utils.json import loads

    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT c.dataset_ids, c.hypothesis, e.tier, e.sharpe, e.fitness,
                   e.turnover, e.reason
            FROM expression_candidates c
            JOIN alphas a ON a.id = c.alpha_id
            JOIN evaluations e ON e.alpha_id = a.id
            WHERE c.hypothesis LIKE 'EXPLORATION%'
              AND e.id = (
                  SELECT e2.id FROM evaluations e2
                  WHERE e2.alpha_id = a.id ORDER BY e2.rowid DESC LIMIT 1
              )
            ORDER BY e.created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    recent: list[dict[str, Any]] = []
    by_dataset: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = row_to_dict(row) or {}
        datasets = [str(value) for value in (loads(item.get("dataset_ids"), []) or []) if value]
        recent.append(
            {
                "thesis": str(item.get("hypothesis") or "")[:220],
                "datasets": datasets,
                "tier": item.get("tier"),
                "sharpe": item.get("sharpe"),
                "fitness": item.get("fitness"),
                "turnover": item.get("turnover"),
                "reason": str(item.get("reason") or "")[:160],
            }
        )
        for dataset in datasets:
            stats = by_dataset.setdefault(
                dataset, {"count": 0, "best_sharpe": None, "best_fitness": None}
            )
            stats["count"] += 1
            for key, value in (
                ("best_sharpe", item.get("sharpe")),
                ("best_fitness", item.get("fitness")),
            ):
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    continue
                if stats[key] is None or number > stats[key]:
                    stats[key] = number
    return {"recent": recent, "by_dataset": by_dataset}
