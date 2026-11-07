"""Persistent research notes shared by all research workers.

Each dataset/region pair has one note. A note records what the last cycles
tried, which structural families are exhausted, what failed, and which
questions are still open. Both parallel researchers read it before starting,
so a new cycle continues from prior work instead of starting from scratch.
"""

from __future__ import annotations

import uuid
from typing import Any

from ..config import Config
from ..utils.json import dumps, loads
from ..utils.time import utc_now_iso
from .connection import connection, row_to_dict, transaction

_JSON_FIELDS = ("failures_json", "history_json")


def _decode(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    item = dict(row)
    item["failures"] = loads(item.pop("failures_json", None), {}) or {}
    item["history"] = loads(item.pop("history_json", None), []) or []
    item["open_questions"] = loads(item.pop("open_questions", None), []) or []
    item["tried_families"] = loads(item.pop("tried_families", None), []) or []
    return item


def get_note(
    config: Config,
    dataset_id: str,
    region: str,
    delay: int | None,
    universe: str | None,
) -> dict[str, Any] | None:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT * FROM research_notes WHERE dataset_id = ? AND region = ? "
            "AND delay = ? AND universe = ?",
            (str(dataset_id), str(region or "").upper(), int(delay or 0), str(universe or "")),
        ).fetchone()
    return _decode(row_to_dict(row))


def upsert_note(
    config: Config,
    *,
    dataset_id: str,
    region: str,
    delay: int | None,
    universe: str | None,
    worker: str,
    summary: str,
    open_questions: list[str] | None = None,
    tried_families: list[str] | None = None,
    best_sharpe: float | None = None,
    best_fitness: float | None = None,
    failures: dict[str, Any] | None = None,
    history_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    dataset_id = str(dataset_id)
    region = str(region or "").upper()
    delay = int(delay or 0)
    universe = str(universe or "")
    now = utc_now_iso()
    with transaction(config) as conn:
        existing = conn.execute(
            "SELECT * FROM research_notes WHERE dataset_id = ? AND region = ? "
            "AND delay = ? AND universe = ?",
            (dataset_id, region, delay, universe),
        ).fetchone()
        current = _decode(row_to_dict(existing))
        history = list((current or {}).get("history") or [])
        if history_entry:
            history.append(history_entry)
        history = history[-20:]
        cycle_count = int((current or {}).get("cycle_count") or 0) + 1
        if current:
            conn.execute(
                "UPDATE research_notes SET worker = ?, cycle_count = ?, summary = ?, "
                "open_questions = ?, tried_families = ?, best_sharpe = ?, "
                "best_fitness = ?, failures_json = ?, history_json = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    worker,
                    cycle_count,
                    summary,
                    dumps(open_questions or []),
                    dumps(tried_families or []),
                    best_sharpe,
                    best_fitness,
                    dumps(failures or {}),
                    dumps(history),
                    now,
                    current["id"],
                ),
            )
            note_id = current["id"]
        else:
            note_id = f"RN-{uuid.uuid4().hex[:10]}"
            conn.execute(
                "INSERT INTO research_notes("
                "id, dataset_id, region, delay, universe, worker, cycle_count, "
                "summary, open_questions, tried_families, best_sharpe, best_fitness, "
                "failures_json, history_json, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    note_id,
                    dataset_id,
                    region,
                    delay,
                    universe,
                    worker,
                    cycle_count,
                    summary,
                    dumps(open_questions or []),
                    dumps(tried_families or []),
                    best_sharpe,
                    best_fitness,
                    dumps(failures or {}),
                    dumps(history),
                    now,
                    now,
                ),
            )
    return get_note(config, dataset_id, region, delay, universe) or {}


def recent_notes(config: Config, limit: int = 5) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT * FROM research_notes ORDER BY updated_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    return [_decode(row_to_dict(row)) or {} for row in rows]


def list_notes(config: Config, limit: int = 50) -> list[dict[str, Any]]:
    return recent_notes(config, limit=limit)
