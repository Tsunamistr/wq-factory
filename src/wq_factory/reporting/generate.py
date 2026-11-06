"""Generate daily/direction/weekly/monthly reports."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from ..config import Config
from ..db.connection import connection, transaction
from ..logging import get_logger
from ..policies import quota
from ..utils.json import dumps
from ..utils.time import DEFAULT_TZ, date_local, iso_week_local, local_now, month_local, utc_now_iso
from .facts import cycle_facts, daily_facts, direction_facts, range_facts
from .quality import validate_report
from .render import render

logger = get_logger("reporting")


def _report_id() -> str:
    return f"RPT-{local_now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"


def _next_version(config: Config, report_type: str, scope_id: str | None) -> int:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM reports WHERE report_type = ? AND COALESCE(scope_id, '') = COALESCE(?, '')",
            (report_type, scope_id),
        ).fetchone()
        return int(row["v"] or 0) + 1


def _write_report(
    config: Config,
    *,
    report_type: str,
    scope_id: str | None,
    period_start: str | None,
    period_end: str | None,
    title: str,
    file_path: Path,
    facts: dict[str, Any],
    template_name: str,
) -> Path:
    content = render(template_name, facts)
    issues = validate_report(content, facts)
    if issues:
        logger.warning("Report quality warnings for %s: %s", file_path, issues)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding="utf-8")

    version = _next_version(config, report_type, scope_id)
    with transaction(config) as conn:
        conn.execute(
            """
            INSERT INTO reports(
                id, report_type, scope_id, period_start, period_end, title,
                file_path, facts_json, content_md, version, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _report_id(),
                report_type,
                scope_id,
                period_start,
                period_end,
                title,
                str(file_path),
                dumps(facts),
                content,
                version,
                utc_now_iso(),
            ),
        )
    logger.info("Generated %s report: %s", report_type, file_path)
    return file_path


def generate_daily_report(config: Config, date_str: str | None = None) -> Path:
    date_str = date_str or date_local()
    facts = daily_facts(config, date_str)
    path = config.reports_dir / "daily" / f"{date_str}.md"
    return _write_report(
        config,
        report_type="daily",
        scope_id=date_str,
        period_start=date_str,
        period_end=date_str,
        title=f"{date_str} 日报",
        file_path=path,
        facts=facts,
        template_name="daily.md.j2",
    )


def generate_cycle_report(config: Config, now=None) -> Path:
    """Generate a daily report aligned to the quota reset cycle."""
    end = quota.completed_cycle_end(config, now)
    start = quota.completed_cycle_start(config, now)
    date_str = end.astimezone(DEFAULT_TZ).strftime("%Y-%m-%d")
    facts = cycle_facts(config, start, end)
    path = config.reports_dir / "daily" / f"{date_str}-cycle.md"
    return _write_report(
        config,
        report_type="daily",
        scope_id=f"cycle:{date_str}",
        period_start=start.isoformat(timespec="seconds"),
        period_end=end.isoformat(timespec="seconds"),
        title=f"{date_str} 日报（额度周期）",
        file_path=path,
        facts=facts,
        template_name="daily.md.j2",
    )


def generate_direction_report(config: Config, direction_id: str) -> Path:
    facts = direction_facts(config, direction_id)
    path = config.reports_dir / "directions" / f"{direction_id}.md"
    return _write_report(
        config,
        report_type="direction",
        scope_id=direction_id,
        period_start=facts["direction"].get("started_at"),
        period_end=facts["direction"].get("ended_at"),
        title=f"方向报告 {direction_id}",
        file_path=path,
        facts=facts,
        template_name="direction.md.j2",
    )


def generate_weekly_report(config: Config, end_date: str | None = None) -> Path:
    end = datetime.fromisoformat(end_date).date() if end_date else local_now().date()
    start = end - timedelta(days=6)
    facts = range_facts(config, start.isoformat(), end.isoformat(), "weekly")
    week = iso_week_local()
    path = config.reports_dir / "weekly" / f"{week}.md"
    return _write_report(
        config,
        report_type="weekly",
        scope_id=week,
        period_start=start.isoformat(),
        period_end=end.isoformat(),
        title=f"{week} 周报",
        file_path=path,
        facts=facts,
        template_name="weekly.md.j2",
    )


def generate_monthly_report(config: Config, year_month: str | None = None) -> Path:
    year_month = year_month or month_local()
    year, month = [int(part) for part in year_month.split("-", 1)]
    start = date(year, month, 1)
    if month == 12:
        end = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        end = date(year, month + 1, 1) - timedelta(days=1)
    facts = range_facts(config, start.isoformat(), end.isoformat(), "monthly")
    path = config.reports_dir / "monthly" / f"{year_month}.md"
    return _write_report(
        config,
        report_type="monthly",
        scope_id=year_month,
        period_start=start.isoformat(),
        period_end=end.isoformat(),
        title=f"{year_month} 月报",
        file_path=path,
        facts=facts,
        template_name="monthly.md.j2",
    )


def list_reports(config: Config, limit: int = 50) -> list[dict[str, Any]]:
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT id, report_type, scope_id, title, file_path, version, created_at "
            "FROM reports ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
