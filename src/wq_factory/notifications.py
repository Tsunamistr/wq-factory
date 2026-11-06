"""Simple alert/notification sink.

Alerts are written to data/alerts.log and reports/alerts/YYYY-MM-DD.md so a
human can inspect them later. External channels can be added later.
"""

from __future__ import annotations

import json
from typing import Any

from .config import Config
from .db.connection import transaction
from .utils.json import dumps
from .utils.time import date_local, utc_now_iso


def alert(config: Config, level: str, title: str, detail: Any = None) -> None:
    now = utc_now_iso()
    payload = {"time": now, "level": level.upper(), "title": title, "detail": detail}
    config.data_dir.mkdir(parents=True, exist_ok=True)
    with (config.data_dir / "alerts.log").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    alert_dir = config.reports_dir / "alerts"
    alert_dir.mkdir(parents=True, exist_ok=True)
    path = alert_dir / f"{date_local()}.md"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"## {now} · {payload['level']} · {title}\n\n")
        if detail is not None:
            handle.write(f"```json\n{dumps(detail)}\n```\n\n")

    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO event_log(trace_id, actor, event, entity_type, entity_id, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (None, "kernel", "alert", "alert", None, dumps(payload), now),
        )


def list_alerts(config: Config, limit: int = 50) -> list[dict[str, Any]]:
    path = config.data_dir / "alerts.log"
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    result: list[dict[str, Any]] = []
    index = 0
    while index < len(text):
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        try:
            item, index = decoder.raw_decode(text, index)
        except ValueError:
            break
        if isinstance(item, dict):
            result.append(item)
    return result[-limit:]
