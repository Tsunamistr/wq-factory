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
    sources: Any = None,
    candidate_id: str | None = None,
    alpha_id: str | None = None,
    outcome: str | None = None,
) -> str:
    idea_id = _id("I")
    now = utc_now_iso()
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO ideas(id, scope, scope_id, title, description, rationale,
                              expected_value, cost_estimate, priority, status,
                              evidence_json, candidate_id, alpha_id, outcome,
                              sources_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                candidate_id,
                alpha_id,
                outcome,
                dumps(sources) if sources is not None else None,
                now,
                now,
            ),
        )
    return idea_id


def update_idea_link(
    config: Config,
    idea_id: str,
    *,
    candidate_id: str | None = None,
    alpha_id: str | None = None,
    outcome: str | None = None,
) -> None:
    with transaction(config) as conn:
        conn.execute(
            """
            UPDATE ideas
            SET candidate_id = COALESCE(?, candidate_id),
                alpha_id = COALESCE(?, alpha_id),
                outcome = COALESCE(?, outcome),
                updated_at = ?
            WHERE id = ?
            """,
            (candidate_id, alpha_id, outcome, utc_now_iso(), idea_id),
        )


def link_ideas(config: Config) -> dict[str, int]:
    """Link expression ideas to candidates/alphas and refresh their outcome.

    The research brief saves ideas before candidates are created, so the link
    is reconciled afterwards by exact expression match.
    """
    counts = {"linked": 0, "no_candidate": 0, "updated": 0}
    with transaction(config) as conn:
        rows = conn.execute(
            """
            SELECT i.id AS idea_id, i.title, i.outcome,
                   c.id AS candidate_id, c.status AS candidate_status,
                   a.id AS alpha_id, a.status AS alpha_status,
                   e.tier AS tier,
                   s.status AS submission_status
            FROM ideas i
            LEFT JOIN expression_candidates c ON c.expression = i.title
            LEFT JOIN alphas a ON a.id = c.alpha_id
            LEFT JOIN evaluations e ON e.alpha_id = a.id
                AND e.id = (SELECT e2.id FROM evaluations e2 WHERE e2.alpha_id = a.id ORDER BY e2.rowid DESC LIMIT 1)
            LEFT JOIN submissions s ON s.alpha_id = a.id
                AND s.id = (SELECT s2.id FROM submissions s2 WHERE s2.alpha_id = a.id ORDER BY s2.rowid DESC LIMIT 1)
            WHERE i.scope = 'brief_expression'
            """
        ).fetchall()
        for row in rows:
            candidate_id = row["candidate_id"]
            alpha_id = row["alpha_id"]
            if not candidate_id:
                outcome = "no_candidate"
            elif row["submission_status"] == "SUBMITTED":
                outcome = "submitted"
            elif row["submission_status"] == "REJECTED":
                outcome = "submission_rejected"
            elif row["alpha_status"] in {"REJECTED", "CHECK_FAILED"}:
                outcome = "rejected"
            elif row["tier"]:
                outcome = f"tier_{row['tier']}"
            elif alpha_id:
                outcome = "simulated"
            else:
                outcome = "candidate"
            conn.execute(
                "UPDATE ideas SET candidate_id = ?, alpha_id = ?, outcome = ?, updated_at = ? WHERE id = ?",
                (candidate_id, alpha_id, outcome, utc_now_iso(), row["idea_id"]),
            )
            if candidate_id:
                counts["linked"] += 1
            else:
                counts["no_candidate"] += 1
            if outcome != row["outcome"]:
                counts["updated"] += 1

        # Non-expression ideas are not directly executable. Tag them by scope so
        # they do not show up as "unknown" in reports.
        conn.execute(
            """
            UPDATE ideas
            SET outcome = CASE scope
                    WHEN 'brief_direction' THEN 'direction'
                    WHEN 'brief_hypothesis' THEN 'hypothesis'
                    WHEN 'daily' THEN 'insight'
                    WHEN 'dataset_matrix' THEN 'dataset_scan'
                    WHEN 'paper' THEN 'paper'
                    ELSE 'unlinked'
                END,
                updated_at = ?
            WHERE scope != 'brief_expression'
              AND (outcome IS NULL OR outcome = '')
            """,
            (utc_now_iso(),),
        )
    return counts


def list_ideas_by_outcome(
    config: Config,
    *,
    outcome: str | None = None,
    scope: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    query = "SELECT * FROM ideas WHERE 1=1"
    params: list[Any] = []
    if outcome:
        query += " AND outcome = ?"
        params.append(outcome)
    if scope:
        query += " AND scope = ?"
        params.append(scope)
    query += " ORDER BY updated_at DESC, priority ASC LIMIT ?"
    params.append(limit)
    with connection(config) as conn:
        rows = conn.execute(query, params).fetchall()
        return [row_to_dict(row) for row in rows]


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
