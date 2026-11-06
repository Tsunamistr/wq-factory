"""Use the Knowledge Curator agent to turn a day's facts into knowledge entries."""

from __future__ import annotations

from typing import Any

from ..agents.service import run_curator
from ..config import Config
from ..db.knowledge import add_highlight, add_idea, add_lesson, list_highlights, list_ideas, list_lessons
from ..logging import get_logger
from ..utils.time import date_local
from .facts import daily_facts

logger = get_logger("reporting.curator")


def curate_daily(config: Config, date_str: str | None = None) -> dict[str, int]:
    date_str = date_str or date_local()
    facts = daily_facts(config, date_str)
    context = {
        "date": date_str,
        "facts": facts,
        "existing_lessons": [item.get("title") for item in list_lessons(config, limit=50)],
        "existing_highlights": [item.get("title") for item in list_highlights(config, limit=50)],
        "existing_ideas": [item.get("title") for item in list_ideas(config, limit=50)],
    }
    result = run_curator(config, context)
    if not result:
        logger.warning("Curator agent returned no usable JSON")
        return {"lessons": 0, "highlights": 0, "ideas": 0}

    existing_lessons = {str(item.get("title")) for item in list_lessons(config, limit=200)}
    existing_highlights = {str(item.get("title")) for item in list_highlights(config, limit=200)}
    existing_ideas = {str(item.get("title")) for item in list_ideas(config, limit=200)}

    counts = {"lessons": 0, "highlights": 0, "ideas": 0}
    for item in result.get("lessons") or []:
        title = str(item.get("title") or "").strip()
        if not title or title in existing_lessons:
            continue
        add_lesson(
            config,
            title=title,
            description=str(item.get("description") or ""),
            category=str(item.get("category") or "general"),
            scope="daily",
            scope_id=date_str,
            remediation=item.get("remediation"),
            confidence=float(item.get("confidence") or 0.5),
        )
        existing_lessons.add(title)
        counts["lessons"] += 1

    for item in result.get("highlights") or []:
        title = str(item.get("title") or "").strip()
        if not title or title in existing_highlights:
            continue
        add_highlight(
            config,
            title=title,
            description=str(item.get("description") or ""),
            category=str(item.get("category") or "general"),
            scope="daily",
            scope_id=date_str,
            replication_steps=item.get("replication_steps"),
        )
        existing_highlights.add(title)
        counts["highlights"] += 1

    for item in result.get("ideas") or []:
        title = str(item.get("title") or "").strip()
        if not title or title in existing_ideas:
            continue
        add_idea(
            config,
            title=title,
            description=str(item.get("description") or ""),
            scope="daily",
            scope_id=date_str,
            rationale=item.get("rationale"),
            priority=int(item.get("priority") or 100),
        )
        existing_ideas.add(title)
        counts["ideas"] += 1

    logger.info("Curator added %s", counts)
    return counts
