"""Local registry for SPC submissions.

The platform only lets us patch weight, so the local registry is the source of
truth for prompt text, thesis and the original sample output.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..utils.json import dumps, loads
from ..utils.time import utc_now, utc_now_iso


def _new_id() -> str:
    return f"SPC-{utc_now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"


def register(
    config: Config,
    *,
    platform_id: str,
    name: str,
    prompt: str,
    sample_output: str,
    model_family: str,
    frequency: str,
    weight: float,
    thesis: str | None = None,
    source: str = "manual",
) -> dict[str, Any]:
    now = utc_now_iso()
    record_id = _new_id()
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO spc_prompts(
                id, platform_id, name, prompt, sample_output, model_family,
                frequency, weight, thesis, source, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
            """,
            (
                record_id,
                platform_id,
                name,
                prompt,
                sample_output,
                model_family,
                frequency,
                float(weight),
                thesis,
                source,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM spc_prompts WHERE id = ?", (record_id,)).fetchone()
    return row_to_dict(row) or {}


def list_prompts(config: Config, limit: int = 50) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT * FROM spc_prompts ORDER BY created_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [row_to_dict(row) or {} for row in rows]


def update_weight(config: Config, record_id: str, weight: float) -> None:
    with transaction(config) as conn:
        conn.execute(
            "UPDATE spc_prompts SET weight = ?, updated_at = ? WHERE id = ?",
            (round(float(weight), 2), utc_now_iso(), record_id),
        )


def touch_checked(config: Config, record_id: str, status: str, note: str | None = None) -> None:
    with transaction(config) as conn:
        conn.execute(
            "UPDATE spc_prompts SET status = ?, last_note = ?, last_checked_at = ?, updated_at = ? WHERE id = ?",
            (status, note, utc_now_iso(), utc_now_iso(), record_id),
        )


def find_by_platform_id(config: Config, platform_id: str) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT * FROM spc_prompts WHERE platform_id = ? ORDER BY created_at DESC LIMIT 1",
            (platform_id,),
        ).fetchone()
    return row_to_dict(row)


def record_board_snapshot(config: Config, board: str, payload: dict[str, Any]) -> None:
    now = utc_now_iso()
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO spc_board_snapshots(board, captured_at, payload_json)
            VALUES (?, ?, ?)
            """,
            (board, now, dumps(payload)),
        )


def latest_board_snapshot(config: Config, board: str) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT * FROM spc_board_snapshots WHERE board = ? ORDER BY captured_at DESC LIMIT 1",
            (board,),
        ).fetchone()
    item = row_to_dict(row)
    if not item:
        return None
    item["payload"] = loads(item.get("payload_json"), {})
    return item
