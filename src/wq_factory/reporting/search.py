"""Report search."""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict


def search_reports(config: Config, query: str, limit: int = 20) -> list[dict[str, Any]]:
    pattern = f"%{query}%"
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT id, report_type, scope_id, title, file_path, version, created_at
            FROM reports
            WHERE title LIKE ? OR content_md LIKE ? OR facts_json LIKE ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (pattern, pattern, pattern, limit),
        ).fetchall()
        return [row_to_dict(row) for row in rows]
