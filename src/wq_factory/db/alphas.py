"""Alpha persistence helpers."""

from __future__ import annotations

import ast
import uuid
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..expressions.hash import canonical_settings, expression_hash, normalize_expression
from ..expressions.lint import ensure_valid
from ..platform.settings import python_settings
from ..utils.json import dumps, loads
from ..utils.time import utc_now, utc_now_iso


def _new_alpha_id() -> str:
    return f"A-{utc_now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"


def create_alpha(
    config: Config,
    expression: str,
    settings: dict[str, Any],
    *,
    direction_id: str | None = None,
    hypothesis_id: str | None = None,
    parent_alpha_id: str | None = None,
    is_exploration: bool = False,
    status: str = "LINTED",
) -> dict[str, Any]:
    language = str(settings.get("language") or "FASTEXPR").upper()
    if language == "PYTHON":
        # Python code must keep its indentation and must not go through the
        # FASTEXPR linter. Only a syntax check is safe at this layer.
        try:
            ast.parse(expression)
        except SyntaxError as exc:
            raise ValueError(f"Invalid Python alpha: {exc}") from exc
        normalized = expression.strip()
        resolved = python_settings(settings)
        settings_json = canonical_settings(resolved)
        key = expression_hash("PYTHON\n" + normalized, resolved)
    else:
        ensure_valid(expression)
        normalized = normalize_expression(expression)
        settings_json = canonical_settings(settings)
        key = expression_hash(normalized, settings)
    now = utc_now_iso()

    with transaction(config) as conn:
        existing = conn.execute("SELECT * FROM alphas WHERE expression_hash = ?", (key,)).fetchone()
        if existing:
            return row_to_dict(existing) or {}

        alpha_id = _new_alpha_id()
        conn.execute(
            """
            INSERT INTO alphas(
                id, direction_id, hypothesis_id, parent_alpha_id, expression,
                expression_norm, expression_hash, settings_json, is_exploration,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                alpha_id,
                direction_id,
                hypothesis_id,
                parent_alpha_id,
                normalized,
                normalized,
                key,
                settings_json,
                1 if is_exploration else 0,
                status,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM alphas WHERE id = ?", (alpha_id,)).fetchone()
        return row_to_dict(row) or {}


def get_alpha(config: Config, alpha_id: str) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute("SELECT * FROM alphas WHERE id = ?", (alpha_id,)).fetchone()
        return row_to_dict(row)


def get_alpha_by_platform_id(config: Config, platform_alpha_id: str) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT * FROM alphas WHERE platform_alpha_id = ? ORDER BY created_at DESC LIMIT 1",
            (platform_alpha_id,),
        ).fetchone()
        return row_to_dict(row)


def list_alphas(config: Config, limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
    with connection(config) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM alphas WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM alphas ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [row_to_dict(row) for row in rows]


def set_alpha_status(config: Config, alpha_id: str, status: str, **fields: Any) -> None:
    updates = {"status": status, "updated_at": utc_now_iso(), **fields}
    assignments = ", ".join(f"{key} = ?" for key in updates)
    values = list(updates.values()) + [alpha_id]
    with transaction(config) as conn:
        conn.execute(f"UPDATE alphas SET {assignments} WHERE id = ?", values)


def mark_simulated(
    config: Config,
    alpha_id: str,
    platform_alpha_id: str,
    raw_result: dict[str, Any],
    job_id: str | None = None,
) -> None:
    now = utc_now_iso()
    with transaction(config) as conn:
        conn.execute(
            """
            UPDATE alphas
            SET platform_alpha_id = ?, status = 'SIMULATED', updated_at = ?
            WHERE id = ?
            """,
            (platform_alpha_id, now, alpha_id),
        )
        conn.execute(
            """
            INSERT INTO simulation_results(alpha_id, job_id, platform_alpha_id, raw_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (alpha_id, job_id, platform_alpha_id, dumps(raw_result), now),
        )


def get_latest_simulation_result(config: Config, alpha_id: str) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT raw_json FROM simulation_results WHERE alpha_id = ? ORDER BY id DESC LIMIT 1",
            (alpha_id,),
        ).fetchone()
        if row is None:
            return None
        return loads(row["raw_json"], {})
