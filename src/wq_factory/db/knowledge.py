"""Knowledge persistence: lessons, highlights, ideas."""

from __future__ import annotations

import uuid
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..utils.json import dumps
from ..utils.time import utc_now, utc_now_iso


def _id(prefix: str) -> str:
    return f"{prefix}-{utc_now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"


def add_lesson(
    config: Config,
    *,
    title: str,
    description: str,
    category: str = "general",
    scope: str = "global",
    scope_id: str | None = None,
    evidence: Any = None,
    remediation: str | None = None,
    confidence: float = 0.5,
    tags: list[str] | None = None,
) -> str:
    lesson_id = _id("L")
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO lessons(id, scope, scope_id, category, title, description,
                                evidence_json, remediation, confidence, tags, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                lesson_id,
                scope,
                scope_id,
                category,
                title,
                description,
                dumps(evidence) if evidence is not None else None,
                remediation,
                confidence,
                dumps(tags or []),
                utc_now_iso(),
            ),
        )
    return lesson_id


def add_highlight(
    config: Config,
    *,
    title: str,
    description: str,
    category: str = "general",
    scope: str = "global",
    scope_id: str | None = None,
    evidence: Any = None,
    replication_steps: str | None = None,
    tags: list[str] | None = None,
) -> str:
    highlight_id = _id("H")
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO highlights(id, scope, scope_id, category, title, description,
                                   evidence_json, replication_steps, tags, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                highlight_id,
                scope,
                scope_id,
                category,
                title,
                description,
                dumps(evidence) if evidence is not None else None,
                replication_steps,
                dumps(tags or []),
                utc_now_iso(),
            ),
        )
    return highlight_id


def add_idea(
    config: Config,
    *,
    title: str,
    description: str,
    scope: str = "global",
    scope_id: str | None = None,
    rationale: str | None = None,
    expected_value: float | None = None,
    cost_estimate: float | None = None,
    priority: int = 100,
    evidence: Any = None,
) -> str:
    idea_id = _id("I")
    now = utc_now_iso()
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO ideas(id, scope, scope_id, title, description, rationale,
                              expected_value, cost_estimate, priority, status,
                              evidence_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                idea_id,
                scope,
                scope_id,
                title,
                description,
                rationale,
                expected_value,
                cost_estimate,
                priority,
                "NEW",
                dumps(evidence) if evidence is not None else None,
                now,
                now,
            ),
        )
    return idea_id


def list_lessons(config: Config, limit: int = 50) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute("SELECT * FROM lessons ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [row_to_dict(row) for row in rows]


def list_highlights(config: Config, limit: int = 50) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute("SELECT * FROM highlights ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [row_to_dict(row) for row in rows]


def list_ideas(config: Config, limit: int = 50) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute("SELECT * FROM ideas ORDER BY priority ASC, created_at DESC LIMIT ?", (limit,)).fetchall()
        return [row_to_dict(row) for row in rows]
