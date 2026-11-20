"""Submission persistence."""

from __future__ import annotations

import uuid
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..utils.json import dumps
from ..utils.time import utc_now, utc_now_iso


def _new_submission_id() -> str:
    return f"SUB-{utc_now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"


def create_submission(
    config: Config,
    alpha_id: str,
    platform_alpha_id: str,
    tier: str,
    check_snapshot: dict[str, Any] | None = None,
) -> str:
    submission_id = _new_submission_id()
    now = utc_now_iso()
    with transaction(config) as conn:
        # A deferred retry must reuse the open row instead of creating a new
        # submission record every five minutes.
        existing = conn.execute(
            "SELECT id FROM submissions WHERE alpha_id = ? "
            "AND status IN ('QUEUED','PENDING','SUBMITTING') "
            "ORDER BY created_at DESC LIMIT 1",
            (alpha_id,),
        ).fetchone()
        if existing is not None:
            conn.execute(
                "UPDATE submissions SET status = 'QUEUED', updated_at = ?, "
                "reject_reason = NULL WHERE id = ?",
                (now, existing["id"]),
            )
            return str(existing["id"])
        conn.execute(
            """
            INSERT INTO submissions(
                id, alpha_id, platform_alpha_id, tier, check_snapshot,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                submission_id,
                alpha_id,
                platform_alpha_id,
                tier,
                dumps(check_snapshot) if check_snapshot is not None else None,
                "QUEUED",
                now,
                now,
            ),
        )
    return submission_id


def update_submission(
    config: Config,
    submission_id: str,
    status: str,
    *,
    submitted_at: str | None = None,
    platform_response: Any = None,
    reject_reason: str | None = None,
    os_metrics: Any = None,
) -> None:
    with transaction(config) as conn:
        conn.execute(
            """
            UPDATE submissions
            SET status = ?, submitted_at = COALESCE(?, submitted_at),
                platform_response = ?, reject_reason = ?, os_metrics_json = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                status,
                submitted_at,
                dumps(platform_response) if platform_response is not None else None,
                reject_reason,
                dumps(os_metrics) if os_metrics is not None else None,
                utc_now_iso(),
                submission_id,
            ),
        )


def get_submission(config: Config, submission_id: str) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
        return row_to_dict(row)


def has_submitted(config: Config, platform_alpha_id: str) -> bool:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT 1 FROM submissions WHERE platform_alpha_id = ? AND status IN ('SUBMITTED','SUBMITTING') LIMIT 1",
            (platform_alpha_id,),
        ).fetchone()
        return row is not None
