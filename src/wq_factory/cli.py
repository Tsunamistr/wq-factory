"""Command-line interface for WQ Alpha Factory."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from .agents.runner import AgentRunner
from .config import Config, load_config
from .db.alphas import get_alpha, get_alpha_by_platform_id, list_alphas
from .db.checks import get_latest_evaluation
from .db.connection import connection, init_db
from .db.knowledge import (
    add_highlight,
    add_idea,
    add_lesson,
    link_ideas,
    list_highlights,
    list_ideas,
    list_ideas_by_outcome,
    list_lessons,
)
from .db.quota import latest_quota, quota_history
from .health import health_check
from .jobs.check_worker import CheckWorker
from .jobs.queue import JOB_CHECK, JOB_SUBMIT, JobQueue
from .jobs.service import submit_batch, submit_expression, submit_python_alpha
from .jobs.sim_worker import SimWorker
from .jobs.submit_worker import SubmitWorker
from .notifications import list_alerts
from .policies import budget, quota, quota_feedback, submission
from .reporting.generate import (
    generate_cycle_report,
    generate_daily_report,
    generate_direction_report,
    generate_monthly_report,
    generate_weekly_report,
    list_reports,
)
from .reporting.curator import curate_daily
from .reporting.search import search_reports
from .research.arxiv import save_papers_as_ideas, search_arxiv
from .research.batch import generate_batch
from .spc import client as spc_client
from .spc import designer as spc_designer
from .spc import registry as spc_registry
from .spc import prompts as spc_prompts
from .research.generators import GENERATOR_NAMES, list_generators
from .research import wqb_bridge
from .research.dataset_finder import (
    discover_from_forum,
    discover_from_papers,
    discover_from_text,
)
from .python_alphas.generator import generate_python_alpha
from .python_alphas.validate import validate_python_alpha
from .research.themes import (
    active_themes,
    combined_multiplier,
    matched_themes,
    theme_context,
    theme_priority_bonus,
    themed_neutralization,
    themes_from_checks,
)
from .research.papers import ingest_directory, ingest_document, list_papers, promote_papers_to_ideas, search_papers
from .research.superalpha_flow import daily_submission_count, enqueue_variants, generate_variants
from .research.superalpha import (
    build_payload as build_superalpha_payload,
    list_components as list_superalpha_components,
    list_superalphas,
    simulate_superalpha,
    sync_platform_alphas,
)
from .research.docs import get_document, search_documents
from .research.brief import run_brief
from .research.diagnosis import diagnose_alpha
from .research.feedback import dataset_feedback
from .research.fields import scan_fields
from .research.forum import search_forum
from .research.history import factor_history, saturated_families
from .research.matrix import save_as_ideas as save_matrix_ideas, scan as scan_matrix
from .policies.direction import (
    activate_direction,
    create_direction,
    evaluate_switch,
    get_direction,
    list_directions,
    switch_to,
)
from .scheduler import Scheduler
from .logging import setup_logging
from .platform.client import PlatformClient, PlatformError
from .utils.json import dumps, loads
from .utils.redact import redact


def _config() -> Config:
    config = load_config()
    config.ensure_dirs()
    init_db(config)
    setup_logging(config)
    return config


def _parse_json(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except ValueError as exc:
        raise SystemExit(f"Invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SystemExit("--settings-json must be a JSON object")
    return parsed


def _settings_from_args(args: argparse.Namespace) -> dict[str, Any]:
    settings = _parse_json(args.settings_json)
    for key in ("region", "universe", "neutralization"):
        value = getattr(args, key, None)
        if value is not None:
            settings[key] = value
    for key in ("delay", "decay", "truncation"):
        value = getattr(args, key, None)
        if value is not None:
            settings[key] = value
    return settings


def cmd_init(args: argparse.Namespace) -> int:
    config = _config()
    print(f"Initialized: {config.db_path}")
    print(f"Data dir: {config.data_dir}")
    print(f"Reports dir: {config.reports_dir}")
    return 0


def cmd_auth_check(args: argparse.Namespace) -> int:
    config = _config()
    try:
        client = PlatformClient.from_config(config)
        user = client.get_self()
        summary = {
            "id": user.get("id"),
            "email": user.get("email"),
            "fullName": user.get("fullName") or f"{user.get('firstName', '')} {user.get('lastName', '')}".strip(),
            "level": user.get("level"),
            "onboarding": (user.get("onboarding") or {}).get("status"),
        }
        print(dumps(summary))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Auth check failed: {exc}", file=sys.stderr)
        return 1


def cmd_simulate(args: argparse.Namespace) -> int:
    config = _config()
    expressions = list(args.expression or [])
    if args.expressions_file:
        with open(args.expressions_file, "r", encoding="utf-8") as handle:
            expressions.extend(line.strip() for line in handle if line.strip())
    if not expressions:
        print("No expression provided", file=sys.stderr)
        return 2

    settings = _settings_from_args(args)
    if len(expressions) == 1:
        job_id, alpha = submit_expression(
            config,
            expressions[0],
            settings,
            direction_id=args.direction_id,
            hypothesis_id=args.hypothesis_id,
            is_exploration=args.exploration,
        )
        print(dumps({"job_id": job_id, "alpha_id": alpha.get("id"), "status": alpha.get("status")}))
        return 0

    job_id, alphas = submit_batch(
        config,
        expressions,
        settings,
        direction_id=args.direction_id,
        hypothesis_id=args.hypothesis_id,
        is_exploration=args.exploration,
    )
    print(
        dumps(
            {
                "job_id": job_id,
                "alpha_ids": [alpha.get("id") for alpha in alphas],
                "count": len(alphas),
            }
        )
    )
    return 0


def _resolve_alpha(config: Config, identifier: str):
    from .db.alphas import get_alpha

    alpha = get_alpha(config, identifier)
    if alpha:
        return alpha
    return get_alpha_by_platform_id(config, identifier)


def cmd_worker_sim(args: argparse.Namespace) -> int:
    config = _config()
    worker = SimWorker(config, concurrency=args.concurrency)
    if args.once:
        processed = worker.run_once(max_jobs=args.max_jobs)
        print(dumps({"processed": processed}))
        return 0
    worker.run_forever()
    return 0


def cmd_worker_check(args: argparse.Namespace) -> int:
    config = _config()
    worker = CheckWorker(config, concurrency=args.concurrency)
    if args.once:
        processed = worker.run_once(max_jobs=args.max_jobs)
        print(dumps({"processed": processed}))
        return 0
    worker.run_forever()
    return 0


def cmd_worker_submit(args: argparse.Namespace) -> int:
    config = _config()
    worker = SubmitWorker(config)
    if args.once:
        processed = worker.run_once(max_jobs=args.max_jobs)
        print(dumps({"processed": processed}))
        return 0
    worker.run_forever()
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    config = _config()
    alpha = _resolve_alpha(config, args.alpha_id)
    if not alpha:
        print(f"Alpha not found: {args.alpha_id}", file=sys.stderr)
        return 1
    if not alpha.get("platform_alpha_id"):
        print(f"Alpha has no platform id yet: {alpha['id']}", file=sys.stderr)
        return 1
    queue = JobQueue(config)
    job_id = queue.enqueue(
        JOB_CHECK,
        {
            "alpha_id": alpha["id"],
            "platform_alpha_id": alpha["platform_alpha_id"],
        },
        idempotency_key=f"check:{alpha['id']}:{args.tag}" if args.tag else None,
    )
    print(dumps({"job_id": job_id, "alpha_id": alpha["id"], "platform_alpha_id": alpha["platform_alpha_id"]}))
    return 0


def cmd_requeue_checks(args: argparse.Namespace) -> int:
    """Re-enqueue checks for strong alphas that were lost to check timeouts."""
    config = _config()
    min_sharpe = float(args.min_sharpe)
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.platform_alpha_id, e.quality_score, e.sharpe, e.fitness
            FROM alphas a
            JOIN evaluations e ON e.alpha_id = a.id
            WHERE a.status = 'CHECK_FAILED'
              AND a.platform_alpha_id IS NOT NULL
              AND e.reason LIKE '%timeout%'
              AND e.sharpe >= ?
              AND e.id = (
                  SELECT e2.id FROM evaluations e2
                  WHERE e2.alpha_id = a.id ORDER BY e2.rowid DESC LIMIT 1
              )
              AND NOT EXISTS (
                  SELECT 1 FROM jobs j
                  WHERE j.job_type = 'CHECK'
                    AND j.status IN ('QUEUED','RUNNING','WAITING_PLATFORM','RETRY')
                    AND j.payload_json LIKE '%' || a.id || '%'
              )
            ORDER BY e.sharpe DESC
            """,
            (min_sharpe,),
        ).fetchall()
    queue = JobQueue(config)
    requeued = 0
    for row in rows:
        priority = max(1, min(100, int(round(100 - float(row["quality_score"] or 0) * 95))))
        queue.enqueue(
            JOB_CHECK,
            {"alpha_id": row["id"], "platform_alpha_id": row["platform_alpha_id"]},
            priority=priority,
        )
        requeued += 1
    print(
        dumps(
            {
                "requeued": requeued,
                "min_sharpe": min_sharpe,
                "alphas": [row["id"] for row in rows[:20]],
            }
        )
    )
    return 0


def cmd_evaluation_show(args: argparse.Namespace) -> int:
    config = _config()
    alpha = _resolve_alpha(config, args.alpha_id)
    if not alpha:
        print(f"Alpha not found: {args.alpha_id}", file=sys.stderr)
        return 1
    evaluation = get_latest_evaluation(config, alpha["id"])
    if not evaluation:
        print(f"No evaluation for {alpha['id']}", file=sys.stderr)
        return 1
    print(dumps({"alpha": alpha, "evaluation": evaluation}))
    return 0


def cmd_evaluation_diagnose(args: argparse.Namespace) -> int:
    config = _config()
    alpha = _resolve_alpha(config, args.alpha_id)
    if not alpha:
        print(f"Alpha not found: {args.alpha_id}", file=sys.stderr)
        return 1
    result = diagnose_alpha(config, alpha["id"], save=args.save)
    if result is None:
        print("Evaluator did not return parseable JSON", file=sys.stderr)
        return 1
    print(dumps(result))
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    config = _config()
    alpha = _resolve_alpha(config, args.alpha_id)
    if not alpha:
        print(f"Alpha not found: {args.alpha_id}", file=sys.stderr)
        return 1
    if not alpha.get("platform_alpha_id"):
        print(f"Alpha has no platform id yet: {alpha['id']}", file=sys.stderr)
        return 1
    evaluation = get_latest_evaluation(config, alpha["id"])
    if not evaluation:
        print(f"Alpha {alpha['id']} has no evaluation; run `wq check` first", file=sys.stderr)
        return 1
    queue = JobQueue(config)
    job_id = queue.enqueue(
        JOB_SUBMIT,
        {
            "alpha_id": alpha["id"],
            "platform_alpha_id": alpha["platform_alpha_id"],
            "tier": evaluation.get("tier"),
            "dry_run": not args.confirm,
        },
        idempotency_key=(None if args.confirm else f"dry-run:{alpha['id']}"),
    )
    print(
        dumps(
            {
                "job_id": job_id,
                "alpha_id": alpha["id"],
                "platform_alpha_id": alpha["platform_alpha_id"],
                "tier": evaluation.get("tier"),
                "dry_run": not args.confirm,
            }
        )
    )
    return 0


def cmd_job_list(args: argparse.Namespace) -> int:
    config = _config()
    queue = JobQueue(config)
    jobs = queue.list(status=args.status, limit=args.limit)
    print(dumps(jobs))
    return 0


def cmd_job_status(args: argparse.Namespace) -> int:
    config = _config()
    queue = JobQueue(config)
    job = queue.get(args.job_id)
    if not job:
        print(f"Job not found: {args.job_id}", file=sys.stderr)
        return 1
    events = queue.events(args.job_id)
    print(dumps({"job": job, "events": events}))
    return 0


def cmd_job_wait(args: argparse.Namespace) -> int:
    config = _config()
    queue = JobQueue(config)
    deadline = time.time() + args.timeout
    terminal = {"SUCCEEDED", "FAILED", "DEAD_LETTER", "CANCELLED"}
    while time.time() < deadline:
        job = queue.get(args.job_id)
        if not job:
            print(f"Job not found: {args.job_id}", file=sys.stderr)
            return 1
        if job["status"] in terminal:
            print(dumps(job))
            return 0 if job["status"] == "SUCCEEDED" else 1
        time.sleep(args.interval)
    print(f"Timed out waiting for {args.job_id}", file=sys.stderr)
    return 1


def cmd_alpha_list(args: argparse.Namespace) -> int:
    config = _config()
    alphas = list_alphas(config, limit=args.limit, status=args.status)
    print(dumps(alphas))
    return 0


def cmd_alpha_import(args: argparse.Namespace) -> int:
    config = _config()
    from .db.alphas import create_alpha, mark_simulated
    from .platform.client import PlatformClient

    client = PlatformClient.from_config(config)
    details = client.get_alpha(args.platform_alpha_id)
    expression = (details.get("regular") or {}).get("code")
    settings = details.get("settings") or {}
    if not expression:
        print(f"Alpha {args.platform_alpha_id} has no regular expression", file=sys.stderr)
        return 1
    alpha = create_alpha(config, expression, settings)
    mark_simulated(config, alpha["id"], args.platform_alpha_id, details)
    print(
        dumps(
            {
                "alpha_id": alpha["id"],
                "platform_alpha_id": args.platform_alpha_id,
                "expression": expression,
            }
        )
    )
    return 0


def cmd_alpha_show(args: argparse.Namespace) -> int:
    config = _config()
    alpha = _resolve_alpha(config, args.alpha_id)
    if not alpha:
        print(f"Alpha not found: {args.alpha_id}", file=sys.stderr)
        return 1
    print(dumps(alpha))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config = _config()
    queue = JobQueue(config)
    with connection(config) as conn:
        alpha_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM alphas GROUP BY status ORDER BY status"
        ).fetchall()
        alpha_counts = {row["status"]: int(row["n"]) for row in alpha_rows}
        direction_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM directions GROUP BY status ORDER BY status"
        ).fetchall()
        direction_counts = {row["status"]: int(row["n"]) for row in direction_rows}
        candidate_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM expression_candidates GROUP BY status ORDER BY status"
        ).fetchall()
        candidate_counts = {row["status"]: int(row["n"]) for row in candidate_rows}
    print(
        dumps(
            {
                "jobs": queue.stats(),
                "alphas": alpha_counts,
                "directions": direction_counts,
                "candidates": candidate_counts,
                "db": str(config.db_path),
            }
        )
    )
    return 0


def cmd_concurrency_status(args: argparse.Namespace) -> int:
    from .platform.client import recent_platform_429

    config = _config()
    path = config.data_dir / "llm_concurrency.json"
    payload: dict[str, Any] = {}
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            payload = {"state": "unreadable"}
    else:
        payload = {
            "limit": config.get("agents.max_concurrent_requests", 2),
            "state": "controller not started",
        }
    # Platform 429s are tracked separately and never feed the LLM pool.
    platform_path = config.data_dir / "platform_429.json"
    payload["platform_429_short"] = recent_platform_429(
        float(config.get("agents.dynamic_concurrency.decrease_window_seconds", 600)),
        platform_path,
    )
    payload["platform_429_long"] = recent_platform_429(
        float(config.get("agents.dynamic_concurrency.increase_after_seconds", 1800)),
        platform_path,
    )
    print(dumps(payload))
    return 0


def cmd_config_show(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(redact(config.data)))
    return 0


def _infer_config_value(value: str) -> Any:
    lowered = value.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value


def _set_dotted(data: dict[str, Any], key: str, value: Any) -> None:
    parts = key.split(".")
    node = data
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def cmd_config_set(args: argparse.Namespace) -> int:
    config = _config()
    path = config.root / "config" / "local.yaml"
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            data = {}
    value = _infer_config_value(args.value)
    _set_dotted(data, args.key, value)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    result = {"path": str(path), "key": args.key, "value": value}
    if args.restart:
        completed = subprocess.run(
            ["sudo", "systemctl", "restart", "wq-factory"],
            capture_output=True,
            text=True,
            check=False,
        )
        result["restart"] = completed.returncode == 0
        if completed.returncode != 0:
            result["restart_error"] = completed.stderr[-300:]
    print(dumps(result))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    config = _config()
    scheduler = Scheduler(config, dry_run=args.dry_run)
    if args.once:
        print(dumps(scheduler.tick()))
        return 0
    scheduler.run_forever(with_workers=not args.no_workers)
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    config = _config()
    Scheduler(config).pause()
    print("paused")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    config = _config()
    Scheduler(config).resume()
    print("resumed")
    return 0


def cmd_direction_list(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(list_directions(config, status=args.status)))
    return 0


def cmd_direction_create(args: argparse.Namespace) -> int:
    config = _config()
    direction = create_direction(
        config,
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        dataset_family=args.dataset_family,
        target_pyramids=args.target_pyramid or [],
        target_themes=args.target_theme or [],
        hypothesis_family=args.hypothesis_family,
        thesis=args.thesis,
        is_exploration=args.exploration,
    )
    if args.activate:
        direction = activate_direction(config, direction["id"])
    print(dumps(direction))
    return 0


def cmd_direction_show(args: argparse.Namespace) -> int:
    config = _config()
    direction = get_direction(config, args.direction_id)
    if not direction:
        print(f"Direction not found: {args.direction_id}", file=sys.stderr)
        return 1
    print(dumps({"direction": direction, "switch_evaluation": evaluate_switch(config, direction)}))
    return 0


def cmd_direction_switch(args: argparse.Namespace) -> int:
    config = _config()
    scheduler = Scheduler(config)
    if args.direction_id:
        target = get_direction(config, args.direction_id)
        if not target:
            print(f"Direction not found: {args.direction_id}", file=sys.stderr)
            return 1
    else:
        target = scheduler.next_direction()
    result = switch_to(config, target["id"], args.reason)
    print(dumps(result))
    return 0


def cmd_scheduler_status(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(Scheduler(config, dry_run=args.dry_run).status()))
    return 0


def cmd_prefilter(args: argparse.Namespace) -> int:
    config = _config()
    scheduler = Scheduler(config)
    print(dumps(scheduler.enqueue_checks(limit=args.limit)))
    return 0


def cmd_budget(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(budget.status(config)))
    return 0


def cmd_submission_status(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(submission.status(config)))
    return 0


def cmd_alerts(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(list_alerts(config, limit=args.limit)))
    return 0


def cmd_health_check(args: argparse.Namespace) -> int:
    config = _config()
    result = health_check(config, use_agent=args.agent, fix=args.fix)
    print(dumps(result))
    return 0


def cmd_health_rules(args: argparse.Namespace) -> int:
    from .policies import platform_rules

    config = load_config()
    if args.refresh:
        payload = platform_rules.refresh(
            config, notes="reviewed via `wq health rules --refresh`"
        )
    else:
        payload = platform_rules.staleness(
            config, max_age_days=float(config.get("platform_rules.max_age_days", 30))
        )
    import json as _json

    print(_json.dumps(payload, indent=2, ensure_ascii=False))
    return 0

def cmd_llm_status(args: argparse.Namespace) -> int:
    from .llm.schedule import status

    config = _config()
    print(dumps(status(config)))
    return 0


def cmd_director_status(args: argparse.Namespace) -> int:
    from .policies import runtime_control

    config = _config()
    print(
        dumps(
            {
                "director": runtime_control.read_state(config),
                "quota": quota_feedback.build_state(config),
            }
        )
    )
    return 0


def cmd_osmosis_status(args: argparse.Namespace) -> int:
    from .policies import osmosis

    config = _config()
    print(dumps(osmosis.status(config)))
    return 0


def cmd_osmosis_plan(args: argparse.Namespace) -> int:
    from .policies import osmosis

    config = _config()
    plan, notes, problems, _alphas, _scores = osmosis.build_plan(config)
    steps = osmosis.diff_plan(plan, osmosis.load_state(config))
    print(
        dumps(
            {
                "scopes": {
                    scope: {"alphas": len(members), "points": sum(members.values())}
                    for scope, members in sorted(plan.items())
                },
                "problems": problems,
                "notes": notes,
                "changes": [
                    {"scope": s, "alpha_id": a, "from": o, "to": n}
                    for s, a, o, n in sorted(steps, key=lambda x: x[2] - x[3])
                ],
            }
        )
    )
    return 0


def cmd_osmosis_maintain(args: argparse.Namespace) -> int:
    from .policies import osmosis

    config = _config()
    result = osmosis.maintain(config, dry_run=args.dry_run, force=True, report=not args.no_report)
    print(dumps(result))
    return 0


def cmd_quota(args: argparse.Namespace) -> int:
    config = _config()
    if args.history:
        print(dumps(quota_history(config, limit=args.limit)))
    else:
        state = (
            quota_feedback.sync(config)
            if getattr(args, "sync", False)
            else quota_feedback.build_state(config)
        )
        print(
            dumps(
                {
                    "latest": latest_quota(config),
                    "cycle": quota.status(config),
                    "feedback": state,
                }
            )
        )
    return 0


def cmd_report_daily(args: argparse.Namespace) -> int:
    config = _config()
    path = generate_daily_report(config, date_str=args.date)
    print(path)
    return 0


def cmd_report_cycle(args: argparse.Namespace) -> int:
    config = _config()
    path = generate_cycle_report(config)
    print(path)
    return 0


def cmd_report_direction(args: argparse.Namespace) -> int:
    config = _config()
    path = generate_direction_report(config, args.direction_id)
    print(path)
    return 0


def cmd_report_weekly(args: argparse.Namespace) -> int:
    config = _config()
    path = generate_weekly_report(config, end_date=args.end_date)
    print(path)
    return 0


def cmd_report_monthly(args: argparse.Namespace) -> int:
    config = _config()
    path = generate_monthly_report(config, year_month=args.year_month)
    print(path)
    return 0


def cmd_report_list(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(list_reports(config, limit=args.limit)))
    return 0


def cmd_report_search(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(search_reports(config, args.query, limit=args.limit)))
    return 0


def cmd_report_curate(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(curate_daily(config, date_str=args.date)))
    return 0


def cmd_note_lesson(args: argparse.Namespace) -> int:
    config = _config()
    lesson_id = add_lesson(
        config,
        title=args.title,
        description=args.description,
        category=args.category,
        scope=args.scope,
        scope_id=args.scope_id,
        remediation=args.remediation,
        tags=args.tag or [],
    )
    print(dumps({"lesson_id": lesson_id}))
    return 0


def cmd_note_highlight(args: argparse.Namespace) -> int:
    config = _config()
    highlight_id = add_highlight(
        config,
        title=args.title,
        description=args.description,
        category=args.category,
        scope=args.scope,
        scope_id=args.scope_id,
        replication_steps=args.replication,
        tags=args.tag or [],
    )
    print(dumps({"highlight_id": highlight_id}))
    return 0


def cmd_note_idea(args: argparse.Namespace) -> int:
    config = _config()
    idea_id = add_idea(
        config,
        title=args.title,
        description=args.description,
        scope=args.scope,
        scope_id=args.scope_id,
        rationale=args.rationale,
        priority=args.priority,
    )
    print(dumps({"idea_id": idea_id}))
    return 0


def cmd_knowledge_list(args: argparse.Namespace) -> int:
    config = _config()
    if args.type == "lesson":
        data = list_lessons(config, limit=args.limit)
    elif args.type == "highlight":
        data = list_highlights(config, limit=args.limit)
    else:
        data = list_ideas(config, limit=args.limit)
    print(dumps(data))
    return 0


def cmd_ideas_list(args: argparse.Namespace) -> int:
    config = _config()
    data = list_ideas_by_outcome(
        config,
        outcome=args.outcome,
        scope=args.scope,
        limit=args.limit,
    )
    print(dumps(data))
    return 0


def cmd_ideas_link(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(link_ideas(config)))
    return 0


def cmd_research_docs(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(search_documents(config, args.query, limit=args.limit)))
    return 0


def cmd_research_doc(args: argparse.Namespace) -> int:
    config = _config()
    document = get_document(config, args.document_id)
    if not document:
        print(f"Document not found: {args.document_id}", file=sys.stderr)
        return 1
    print(dumps(document))
    return 0


def cmd_research_notes(args: argparse.Namespace) -> int:
    config = _config()
    from .db.research_notes import list_notes

    print(dumps(list_notes(config, limit=args.limit)))
    return 0


def cmd_research_matrix(args: argparse.Namespace) -> int:
    config = _config()
    regions = [part.strip().upper() for part in args.regions.split(",")] if args.regions else None
    rows = scan_matrix(
        config,
        regions=regions,
        max_pairs=args.max_pairs,
        min_coverage=args.min_coverage,
        max_alpha_count=args.max_alpha_count,
        limit=args.limit,
    )
    idea_ids = save_matrix_ideas(config, rows) if args.save else []
    print(dumps({"rows": rows, "idea_ids": idea_ids}))
    return 0


def cmd_research_brief(args: argparse.Namespace) -> int:
    config = _config()
    result = run_brief(
        config,
        dataset_id=args.dataset_id,
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        query=args.query,
        max_fields=args.max_fields,
        max_papers=args.max_papers,
        agents=args.agents,
        save=args.save,
        submit=args.submit,
        max_submit=args.max_submit,
        neutralization=args.neutralization,
    )
    print(dumps(result))
    return 0


def _read_python_code(args: argparse.Namespace) -> str:
    if getattr(args, "code", None):
        return str(args.code)
    path = getattr(args, "file", None)
    if path:
        return Path(path).expanduser().read_text(encoding="utf-8")
    raise SystemExit("provide --file or --code")


def cmd_python_validate(args: argparse.Namespace) -> int:
    config = _config()
    code = _read_python_code(args)
    result = validate_python_alpha(
        code,
        lookback=args.lookback,
        run_smoke=not args.no_smoke,
    )
    print(dumps(result))
    return 0 if result.get("ok") else 1


def cmd_python_generate(args: argparse.Namespace) -> int:
    config = _config()
    fields: list[dict[str, Any]] = []
    if args.dataset_id:
        fields = scan_fields(
            config,
            dataset_id=args.dataset_id,
            region=args.region,
            delay=args.delay,
            universe=args.universe,
            limit=args.max_fields,
        )
    source_expression = args.source_expression
    settings: dict[str, Any] = {}
    if args.source_alpha_id:
        alpha = get_alpha_by_platform_id(config, args.source_alpha_id) or get_alpha(
            config, args.source_alpha_id
        )
        if alpha:
            source_expression = alpha.get("expression")
            settings = loads(alpha.get("settings_json"), {}) or {}
        else:
            raise SystemExit(f"alpha not found: {args.source_alpha_id}")
    result = generate_python_alpha(
        config,
        idea=args.idea,
        fields=fields,
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        source_expression=source_expression,
        extra_context={"settings": settings} if settings else None,
        max_attempts=args.max_attempts,
    )
    output: dict[str, Any] = {
        "ok": result.get("ok"),
        "attempts": result.get("attempts"),
        "fields": result.get("fields"),
        "lookback": result.get("lookback"),
        "validation": result.get("validation"),
        "notes": result.get("notes"),
    }
    if not result.get("ok"):
        output["errors"] = result.get("errors")
        print(dumps(output))
        return 1
    code = str(result.get("code") or "")
    output["code"] = code
    if args.submit:
        job_id, alpha = submit_python_alpha(
            config,
            code,
            {
                "region": args.region,
                "delay": args.delay,
                "universe": args.universe,
                "neutralization": args.neutralization,
                "lookback": result.get("lookback") or 0,
                "decay": args.decay,
                "truncation": args.truncation,
            },
        )
        output["job_id"] = job_id
        output["alpha_id"] = (alpha or {}).get("id")
    print(dumps(output))
    return 0


def cmd_python_submit(args: argparse.Namespace) -> int:
    config = _config()
    code = _read_python_code(args)
    validation = validate_python_alpha(
        code, lookback=args.lookback, run_smoke=not args.no_smoke
    )
    if not validation.get("ok"):
        print(dumps({"ok": False, "validation": validation}))
        return 1
    job_id, alpha = submit_python_alpha(
        config,
        code,
        {
            "region": args.region,
            "delay": args.delay,
            "universe": args.universe,
            "neutralization": args.neutralization,
            "lookback": args.lookback
            if args.lookback is not None
            else validation.get("suggested_lookback", 0),
            "decay": args.decay,
            "truncation": args.truncation,
        },
    )
    print(
        dumps(
            {
                "ok": True,
                "job_id": job_id,
                "alpha_id": (alpha or {}).get("id"),
                "validation": validation,
            }
        )
    )
    return 0


def _theme_row(theme: dict[str, Any]) -> dict[str, Any]:
    row = dict(theme)
    for key in ("starts", "ends"):
        if row.get(key) is not None:
            row[key] = str(row[key])
    return row


def cmd_themes_list(args: argparse.Namespace) -> int:
    config = _config()
    themes = active_themes(
        config,
        region=args.region,
        delay=args.delay,
        on=args.on,
    )
    print(
        dumps(
            {
                "count": len(themes),
                "themes": [_theme_row(theme) for theme in themes],
            }
        )
    )
    return 0


def cmd_themes_match(args: argparse.Namespace) -> int:
    config = _config()
    settings = {
        "region": args.region,
        "delay": args.delay,
        "universe": args.universe,
        "neutralization": args.neutralization,
    }
    matches = matched_themes(config, settings, args.dataset)
    bonus, names = theme_priority_bonus(config, settings, args.dataset)
    print(
        dumps(
            {
                "settings": settings,
                "dataset": args.dataset,
                "matched": [_theme_row(theme) for theme in matches],
                "combined_multiplier": combined_multiplier(matches),
                "priority_bonus": bonus,
                "matched_names": names,
                "suggested_neutralization": themed_neutralization(
                    config,
                    args.region,
                    args.delay,
                    args.universe,
                    current=args.neutralization,
                ),
                "context": theme_context(
                    config,
                    region=args.region,
                    delay=args.delay,
                    universe=args.universe,
                    settings=settings,
                    dataset_id=args.dataset,
                ),
            }
        )
    )
    return 0


def cmd_themes_discover(args: argparse.Namespace) -> int:
    from .platform.client import PlatformClient

    config = _config()
    client = PlatformClient.from_config(config)
    seen: dict[str, dict[str, Any]] = {}
    with connection(config) as conn:
        if args.region:
            rows = conn.execute(
                "SELECT a.platform_alpha_id, c.region, c.delay, c.universe, c.settings_json "
                "FROM expression_candidates c JOIN alphas a ON a.id = c.alpha_id "
                "WHERE c.region = ? AND a.platform_alpha_id IS NOT NULL "
                "ORDER BY a.created_at DESC LIMIT ?",
                (args.region.upper(), max(1, args.limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT a.platform_alpha_id, c.region, c.delay, c.universe, c.settings_json "
                "FROM expression_candidates c JOIN alphas a ON a.id = c.alpha_id "
                "WHERE a.platform_alpha_id IS NOT NULL "
                "ORDER BY a.created_at DESC LIMIT ?",
                (max(1, args.limit),),
            ).fetchall()
    errors = 0
    for row in rows:
        try:
            details = client.get_alpha(str(row["platform_alpha_id"]))
        except Exception:  # noqa: BLE001
            errors += 1
            continue
        checks = (details.get("is") or {}).get("checks") or []
        settings = json.loads(row["settings_json"] or "{}")
        for theme in themes_from_checks(checks):
            key = str(theme.get("id") or theme.get("name"))
            item = seen.setdefault(
                key,
                {
                    "id": theme.get("id"),
                    "name": theme.get("name"),
                    "multiplier": theme.get("multiplier"),
                    "regions": set(),
                    "delays": set(),
                    "universes": set(),
                    "neutralizations": set(),
                },
            )
            item["regions"].add(row["region"])
            item["delays"].add(row["delay"])
            item["universes"].add(row["universe"])
            item["neutralizations"].add(settings.get("neutralization"))
    themes = []
    for item in seen.values():
        row = dict(item)
        for key in ("regions", "delays", "universes", "neutralizations"):
            row[key] = sorted(str(value) for value in row[key] if value is not None)
        themes.append(row)
    themes.sort(key=lambda item: str(item.get("name") or ""))
    print(
        dumps(
            {
                "sampled_alphas": len(rows),
                "errors": errors,
                "themes": themes,
                "note": "Update config/themes.yaml with ids, rules and dates.",
            }
        )
    )
    return 0


def cmd_research_platform_datasets(args: argparse.Namespace) -> int:
    rows = wqb_bridge.search_datasets(
        _config(),
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        category=args.category,
        search=args.search,
        theme=args.theme,
        min_coverage=args.min_coverage,
        max_alpha_count=args.max_alpha_count,
        limit=args.limit,
    )
    print(dumps({"count": len(rows), "rows": rows}))
    return 0


def cmd_research_platform_fields(args: argparse.Namespace) -> int:
    rows = wqb_bridge.search_fields(
        _config(),
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        search=args.search,
        dataset_id=args.dataset_id,
        field_type=args.type,
        min_coverage=args.min_coverage,
        limit=args.limit,
    )
    print(dumps({"count": len(rows), "rows": rows}))
    return 0


def cmd_research_platform_alphas(args: argparse.Namespace) -> int:
    rows = wqb_bridge.filter_alphas(
        _config(),
        status=args.status,
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        min_sharpe=args.min_sharpe,
        min_fitness=args.min_fitness,
        max_turnover=args.max_turnover,
        order=args.order,
        limit=args.limit,
    )
    print(dumps({"count": len(rows), "rows": rows}))
    return 0


def cmd_research_discover(args: argparse.Namespace) -> int:
    config = _config()
    rows = []
    if args.idea:
        rows = discover_from_text(
            config,
            args.idea,
            region=args.region,
            delay=args.delay,
            universe=args.universe,
            limit=args.limit,
        )
    if not rows and args.query:
        rows = discover_from_forum(
            config,
            args.query,
            region=args.region,
            delay=args.delay,
            universe=args.universe,
            limit=args.limit,
        )
        if not rows:
            rows = discover_from_papers(
                config,
                args.query,
                region=args.region,
                delay=args.delay,
                universe=args.universe,
                limit=args.limit,
            )
    print(dumps({"count": len(rows), "rows": rows}))
    return 0


def cmd_research_batch(args: argparse.Namespace) -> int:
    from .db.candidates import add_candidates
    from .platform.client import PlatformClient
    from .research.brief import build_context
    from .research.history import factor_history

    config = _config()
    context = build_context(
        config,
        dataset_id=args.dataset_id,
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        max_fields=max(args.max_fields, 30),
    )
    operators: set[str] = set()
    try:
        operators = {
            str(item.get("name"))
            for item in PlatformClient.from_config(config).get_operators()
            if item.get("name")
        }
    except Exception:  # noqa: BLE001
        operators = set(context.get("known_operators") or [])
    history = factor_history(config, operators, limit=15, dataset_id=args.dataset_id)
    items = generate_batch(
        config,
        fields=list(context.get("fields") or []),
        settings={
            "region": args.region,
            "delay": args.delay,
            "universe": args.universe,
            "neutralization": args.neutralization,
            "decay": 0,
            "truncation": config.simulation_defaults.get("truncation", 0.08),
        },
        known_operators=operators,
        history=history,
        limit=args.limit,
        pool_size=args.pool_size,
        per_field=args.per_field,
        per_family=args.per_family,
        per_pattern=args.per_pattern,
    )
    added = 0
    if args.save and items:
        added = add_candidates(
            config,
            items,
            source="batch",
            dataset_id=args.dataset_id,
            region=args.region,
            delay=args.delay,
            universe=args.universe,
            priority=55,
        )
    print(dumps({"generated": len(items), "added": added, "items": items}))
    return 0


def cmd_research_generate(args: argparse.Namespace) -> int:
    config = _config()
    windows = None
    if args.windows:
        try:
            windows = tuple(int(part.strip()) for part in args.windows.split(",") if part.strip())
        except ValueError:
            windows = None
    dataset_ids = list(dict.fromkeys(args.dataset_id or []))
    if args.idea:
        from .research.idea_service import generate_from_idea

        result = generate_from_idea(
            config,
            idea=args.idea,
            dataset_ids=dataset_ids,
            region=args.region,
            delay=args.delay,
            universe=args.universe,
            limit=args.limit,
            max_fields=args.max_fields,
            dataset_limit=args.dataset_limit,
            generators=args.generator,
            seed_expressions=args.seed_expression,
            extended_groups=args.extended_groups,
            windows=windows,
            priority=args.priority,
            dry_run=args.dry_run,
            no_llm=args.no_llm,
        )
        print(dumps(result))
        return 0
    if not dataset_ids:
        print(dumps({"error": "provide --dataset-id or --idea"}))
        return 2
    from .research.generator_service import generate_for_dataset

    selected_ids = dataset_ids[: max(1, int(args.limit))]
    base, extra = divmod(int(args.limit), len(selected_ids))
    per_limits = [
        max(1, base + (1 if index < extra else 0))
        for index in range(len(selected_ids))
    ]
    results = []
    for dataset_id, per_limit in zip(selected_ids, per_limits):
        results.append(
            generate_for_dataset(
                config,
                dataset_id=dataset_id,
                region=args.region,
                delay=args.delay,
                universe=args.universe,
                generators=args.generator,
                limit=per_limit,
                focus_fields=args.focus_field,
                seed_expressions=args.seed_expression,
                rationale=args.rationale,
                extended_groups=args.extended_groups,
                windows=windows,
                max_fields=args.max_fields,
                priority=args.priority,
                dry_run=args.dry_run,
            )
        )
    if len(results) == 1:
        print(dumps(results[0]))
    else:
        print(
            dumps(
                {
                    "datasets": results,
                    "generated": sum(int(item.get("generated") or 0) for item in results),
                    "added": sum(int(item.get("added") or 0) for item in results),
                    "items": [item for result in results for item in result.get("items", [])][:50],
                }
            )
        )
    return 0


def cmd_research_datasets(args: argparse.Namespace) -> int:
    from .research.datasets import list_platform_datasets

    config = _config()
    rows = list_platform_datasets(
        config,
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        search=args.search,
        limit=args.limit,
    )
    print(dumps({"count": len(rows), "datasets": rows}))
    return 0


def cmd_research_generators(args: argparse.Namespace) -> int:
    print(dumps({"generators": list_generators()}))
    return 0


def cmd_research_generator_feedback(args: argparse.Namespace) -> int:
    from .research.generator_feedback import summary

    config = _config()
    print(dumps(summary(config, days=args.days, limit=args.limit)))
    return 0


def cmd_research_forum(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(search_forum(config, args.query, max_results=args.max_results)))
    return 0


def cmd_research_history(args: argparse.Namespace) -> int:
    config = _config()
    from .platform.client import PlatformClient

    operators = {
        str(item.get("name"))
        for item in PlatformClient.from_config(config).get_operators()
        if item.get("name")
    }
    history = factor_history(config, operators, limit=args.limit, dataset_id=args.dataset_id)
    print(dumps({"history": history, "saturated_families": saturated_families(history)}))
    return 0


def cmd_research_feedback(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(dataset_feedback(config, args.dataset_id, limit=args.limit)))
    return 0


def cmd_research_fields(args: argparse.Namespace) -> int:
    config = _config()
    rows = scan_fields(
        config,
        dataset_id=args.dataset_id,
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        data_type=args.data_type,
        limit=args.limit,
    )
    print(dumps(rows))
    return 0


def cmd_research_arxiv(args: argparse.Namespace) -> int:
    config = _config()
    papers = search_arxiv(args.query, max_results=args.max_results, category=args.category)
    idea_ids: list[str] = []
    if args.save:
        idea_ids = save_papers_as_ideas(config, papers, priority=args.priority)
    print(dumps({"papers": papers, "idea_ids": idea_ids}))
    return 0


def cmd_research_papers_search(args: argparse.Namespace) -> int:
    config = _config()
    if args.network:
        papers = search_papers(config, args.query, max_results=args.limit)
    else:
        from .research.papers import search_local_papers

        papers = search_local_papers(config, args.query, max_results=args.limit)
    print(dumps(papers))
    return 0


def cmd_research_papers_ingest(args: argparse.Namespace) -> int:
    config = _config()
    path = Path(args.path).expanduser()
    if path.is_dir():
        count = ingest_directory(config, path)
        print(dumps({"directory": str(path), "ingested": count}))
        return 0
    result = ingest_document(config, args.path)
    if result is None:
        print(dumps({"error": f"could not ingest {args.path}"}))
        return 1
    print(dumps({"title": result.get("title"), "source": result.get("source"), "chars": len(result.get("text") or "")}))
    return 0


def cmd_research_forum_import(args: argparse.Namespace) -> int:
    config = _config()
    from .research.forum_local import import_corpus

    result = import_corpus(config, args.path, limit=args.limit)
    print(dumps(result))
    return 0


def cmd_research_forum_search(args: argparse.Namespace) -> int:
    config = _config()
    from .research.forum_local import search_forum_local

    print(dumps(search_forum_local(config, args.query, limit=args.limit)))
    return 0


def cmd_research_forum_stats(args: argparse.Namespace) -> int:
    config = _config()
    from .research.forum_local import forum_stats

    print(dumps(forum_stats(config)))
    return 0


def cmd_research_forum_promote(args: argparse.Namespace) -> int:
    config = _config()
    from .research.forum_local import promote_forum_posts

    ids = promote_forum_posts(config, args.query, limit=args.limit)
    print(dumps({"promoted": ids}))
    return 0


def cmd_research_papers_list(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(list_papers(config, limit=args.limit, source=args.source)))
    return 0


def cmd_research_papers_promote(args: argparse.Namespace) -> int:
    config = _config()
    papers = search_papers(config, args.query or args.dataset_id, max_results=args.limit)
    ids = promote_papers_to_ideas(
        config,
        papers,
        dataset_id=args.dataset_id,
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        limit=args.limit,
        query=args.query,
    )
    print(dumps({"promoted": ids, "papers": [paper.get("title") for paper in papers]}))
    return 0


def cmd_spc_models(args: argparse.Namespace) -> int:
    families = spc_client.model_families(_config())
    print(dumps({"families": families, "count": sum(len(v) for v in families.values())}))
    return 0


def cmd_spc_list(args: argparse.Namespace) -> int:
    config = _config()
    remote = spc_client.list_submissions(config, limit=args.limit)
    local = {row.get("platform_id"): row for row in spc_registry.list_prompts(config, limit=args.limit)}
    rows = []
    for item in remote.get("results") or []:
        platform_id = str(item.get("id"))
        registry = local.get(platform_id) or {}
        rows.append(
            {
                "platform_id": platform_id,
                "name": item.get("name"),
                "model_family": item.get("modelFamily"),
                "frequency": item.get("updateFrequency"),
                "weight": item.get("weight"),
                "status": item.get("status"),
                "last_modified": item.get("lastModified"),
                "local_id": registry.get("id"),
                "thesis": registry.get("thesis"),
            }
        )
    print(dumps({"count": remote.get("count"), "submissions": rows}))
    return 0


def cmd_spc_submit(args: argparse.Namespace) -> int:
    config = _config()
    if args.file:
        spec = loads(Path(args.file).expanduser().read_text(encoding="utf-8"), {}) or {}
    else:
        spec = {
            "name": args.name,
            "prompt": Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
            if args.prompt_file
            else args.prompt,
            "sample_output": Path(args.sample_file).expanduser().read_text(encoding="utf-8")
            if args.sample_file
            else args.sample,
            "model_family": args.model_family,
            "update_frequency": args.frequency,
            "weight": args.weight,
            "thesis": args.thesis,
        }
    name = str(spec.get("name") or "").strip()
    prompt = str(spec.get("prompt") or "")
    sample = spec.get("sample_output") or spec.get("sampleOutput") or ""
    if not isinstance(sample, str):
        sample = dumps(sample)
    model_family = str(spec.get("model_family") or spec.get("modelFamily") or "")
    frequency = str(spec.get("update_frequency") or spec.get("updateFrequency") or "daily")
    weight = float(spec.get("weight") or 0.0)
    errors = spc_client.validate_submission(
        config,
        name=name,
        prompt=prompt,
        sample_output=sample,
        model_family=model_family,
        weight=weight,
        update_frequency=frequency,
    )
    if errors:
        print(dumps({"ok": False, "errors": errors}))
        return 1
    if args.dry_run:
        print(
            dumps(
                {
                    "ok": True,
                    "dry_run": True,
                    "name": name,
                    "prompt_chars": len(prompt),
                    "model_family": model_family,
                    "frequency": frequency,
                    "weight": weight,
                }
            )
        )
        return 0
    response = spc_client.submit(
        config,
        name=name,
        prompt=prompt,
        sample_output=sample,
        model_family=model_family,
        weight=weight,
        update_frequency=frequency,
    )
    record = spc_registry.register(
        config,
        platform_id=str(response.get("id")),
        name=name,
        prompt=prompt,
        sample_output=sample,
        model_family=model_family,
        frequency=frequency,
        weight=weight,
        thesis=spec.get("thesis"),
        source="cli",
    )
    print(dumps({"ok": True, "submission": response, "local_id": record.get("id")}))
    return 0


def cmd_spc_weight(args: argparse.Namespace) -> int:
    config = _config()
    response = spc_client.set_weight(config, args.submission_id, args.weight)
    local = spc_registry.find_by_platform_id(config, args.submission_id)
    if local:
        spc_registry.update_weight(config, str(local.get("id")), args.weight)
    print(dumps({"ok": True, "weight": response.get("weight"), "status": response.get("status")}))
    return 0


def cmd_spc_disable(args: argparse.Namespace) -> int:
    config = _config()
    response = spc_client.disable(config, args.submission_id)
    local = spc_registry.find_by_platform_id(config, args.submission_id)
    if local:
        spc_registry.update_weight(config, str(local.get("id")), 0.0)
        spc_registry.touch_checked(config, str(local.get("id")), "DISABLED")
    print(dumps({"ok": True, "weight": response.get("weight")}))
    return 0


def cmd_spc_board(args: argparse.Namespace) -> int:
    config = _config()
    payload = spc_client.leaderboard(config, board=args.board, limit=args.limit)
    if args.board:
        spc_registry.record_board_snapshot(config, args.board, payload)
    print(dumps(payload))
    return 0


def cmd_spc_me(args: argparse.Namespace) -> int:
    config = _config()
    row = spc_client.my_rank(config, board=args.board)
    print(dumps({"board": args.board, "rank": row}))
    return 0


def cmd_spc_probe(args: argparse.Namespace) -> int:
    """Give zero-weight prompts a small probe weight so they get evaluated."""
    config = _config()
    remote = spc_client.list_submissions(config, limit=100)
    local = {str(row.get("platform_id")) for row in spc_registry.list_prompts(config, 200)}
    changed = []
    skipped = []
    for item in remote.get("results") or []:
        platform_id = str(item.get("id"))
        name = str(item.get("name") or "")
        weight = float(item.get("weight") or 0)
        if weight > 0:
            continue
        if name.startswith("probe-") or platform_id not in local:
            skipped.append({"platform_id": platform_id, "name": name, "reason": "test residue"})
            continue
        if len(changed) >= max(0, int(args.limit)):
            break
        try:
            response = spc_client.set_weight(config, platform_id, args.weight)
        except Exception as exc:  # noqa: BLE001
            skipped.append({"platform_id": platform_id, "name": name, "reason": str(exc)[:120]})
            continue
        record = spc_registry.find_by_platform_id(config, platform_id)
        if record:
            spc_registry.update_weight(config, str(record.get("id")), args.weight)
        changed.append(
            {
                "platform_id": platform_id,
                "name": name,
                "weight": response.get("weight"),
            }
        )
    print(dumps({"changed": changed, "skipped": skipped, "count": len(changed)}))
    return 0


def cmd_spc_reweight(args: argparse.Namespace) -> int:
    """Bulk-set weights for local prompts, skipping test residue."""
    config = _config()
    remote = spc_client.list_submissions(config, limit=100)
    changed = []
    skipped = []
    for item in remote.get("results") or []:
        platform_id = str(item.get("id"))
        name = str(item.get("name") or "")
        weight = float(item.get("weight") or 0)
        if name.startswith("probe-"):
            skipped.append({"platform_id": platform_id, "name": name, "reason": "test residue"})
            continue
        if args.only_zero and weight > 0:
            continue
        if args.min_weight is not None and weight < args.min_weight:
            continue
        if abs(weight - args.weight) < 1e-9:
            continue
        try:
            response = spc_client.set_weight(config, platform_id, args.weight)
        except Exception as exc:  # noqa: BLE001
            skipped.append({"platform_id": platform_id, "name": name, "reason": str(exc)[:120]})
            continue
        record = spc_registry.find_by_platform_id(config, platform_id)
        if record:
            spc_registry.update_weight(config, str(record.get("id")), args.weight)
        changed.append(
            {
                "platform_id": platform_id,
                "name": name,
                "from": weight,
                "to": response.get("weight"),
            }
        )
    print(dumps({"changed": changed, "skipped": skipped, "count": len(changed)}))
    return 0


def cmd_spc_review(args: argparse.Namespace) -> int:
    """Merge platform status with the local registry and rank ready prompts."""
    config = _config()
    remote = spc_client.list_submissions(config, limit=100)
    runs: dict[str, int] = {}
    if not args.skip_runs:
        for item in remote.get("results") or []:
            platform_id = str(item.get("id"))
            try:
                runs[platform_id] = int(
                    spc_client.run_count(config, platform_id)
                )
            except Exception:  # noqa: BLE001
                runs[platform_id] = -1
    local = {
        str(row.get("platform_id")): row
        for row in spc_registry.list_prompts(config, limit=200)
    }
    buckets: dict[str, list[dict[str, Any]]] = {
        "stable": [],
        "unstable": [],
        "failed": [],
        "unknown": [],
    }
    for item in remote.get("results") or []:
        platform_id = str(item.get("id"))
        status = str(item.get("status") or "")
        weight = float(item.get("weight") or 0)
        row = local.get(platform_id) or {}
        entry = {
            "platform_id": platform_id,
            "name": item.get("name"),
            "model_family": item.get("modelFamily"),
            "weight": weight,
            "status": status,
            "runs": runs.get(platform_id, -1),
            "never_evaluated": weight <= 0 and runs.get(platform_id, 0) == 0,
            "last_modified": item.get("lastModified"),
            "local_id": row.get("id"),
            "thesis": (row.get("thesis") or "")[:140],
            "source": row.get("source"),
        }
        lowered = status.lower()
        if "stable" in lowered and "un" not in lowered:
            buckets["stable"].append(entry)
        elif "unstable" in lowered:
            buckets["unstable"].append(entry)
        elif "fail" in lowered:
            buckets["failed"].append(entry)
        else:
            buckets["unknown"].append(entry)
    for key in buckets:
        buckets[key].sort(key=lambda row: row["name"] or "")
    suggestions = [
        {
            "platform_id": row["platform_id"],
            "name": row["name"],
            "suggested_weight": args.target_weight,
            "thesis": row["thesis"],
        }
        for row in buckets["stable"]
        if row["weight"] <= 0
    ][: max(1, int(args.max_picks))]
    print(
        dumps(
            {
                "counts": {key: len(value) for key, value in buckets.items()},
                "total": sum(len(value) for value in buckets.values()),
                "stable": buckets["stable"],
                "unstable": buckets["unstable"],
                "failed": buckets["failed"],
                "unknown": buckets["unknown"][:20],
                "never_evaluated": [
                    {
                        "platform_id": row["platform_id"],
                        "name": row["name"],
                        "weight": row["weight"],
                    }
                    for row in buckets["unknown"]
                    if row["never_evaluated"]
                ],
                "suggested_picks": suggestions,
                "next_step": (
                    "weight=0 prompts are never evaluated. Give them a small "
                    "probe weight (wq spc probe --weight 0.02) so the platform "
                    "runs them, then raise the stable ones."
                ),
            }
        )
    )
    return 0


def cmd_spc_status(args: argparse.Namespace) -> int:
    from .utils.time import utc_now_iso

    config = _config()
    local = spc_registry.list_prompts(config, limit=args.limit)
    board = None
    try:
        board = spc_client.leaderboard(config, board=args.board, limit=5)
    except Exception as exc:  # noqa: BLE001
        board = {"error": str(exc)[:200]}
    active = [row for row in local if str(row.get("status")).upper() not in {"DISABLED", "FAILED"}]
    print(
        dumps(
            {
                "local_count": len(local),
                "active_count": len(active),
                "today_created": sum(
                    1
                    for row in local
                    if str(row.get("created_at") or "")[:10]
                    == utc_now_iso()[:10]
                ),
                "prompts": [
                    {
                        "local_id": row.get("id"),
                        "platform_id": row.get("platform_id"),
                        "name": row.get("name"),
                        "model_family": row.get("model_family"),
                        "frequency": row.get("frequency"),
                        "weight": row.get("weight"),
                        "status": row.get("status"),
                    }
                    for row in local
                ],
                "board": board,
            }
        )
    )
    return 0


def cmd_spc_design(args: argparse.Namespace) -> int:
    config = _config()
    result = spc_designer.design_prompts(
        config,
        count=args.count,
        theme=args.theme,
        universe_note=args.universe,
        model_family=args.model_family,
        frequency=args.frequency,
        max_attempts=args.max_attempts,
    )
    output = {
        "ok": result.get("ok"),
        "count": result.get("count"),
        "prompts": [
            {
                "name": item["name"],
                "thesis": item.get("thesis"),
                "model_family": item.get("model_family"),
                "frequency": item.get("frequency"),
                "prompt": item["prompt"],
                "sample_output": item["sample_output_json"],
            }
            for item in result.get("prompts") or []
        ],
        "guidance": {
            "min_names": result["guidance"]["min_names"],
            "max_names": result["guidance"]["max_names"],
        },
    }
    if not output["prompts"]:
        output["guidance"]["example_prompt"] = result["guidance"]["example_prompt"]
        output["guidance"]["example_sample_output"] = result["guidance"]["example_sample_output"]
    if args.out:
        path = Path(args.out).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dumps(output), encoding="utf-8")
        output["written"] = str(path)
    print(dumps(output))
    return 0


def cmd_superalpha_sync(args: argparse.Namespace) -> int:
    config = _config()
    synced = sync_platform_alphas(config, status=args.status)
    components = list_superalpha_components(
        config, region=args.region, delay=args.delay, universe=args.universe
    )
    print(dumps({"synced": synced, "components": len(components)}))
    return 0


def cmd_superalpha_list(args: argparse.Namespace) -> int:
    config = _config()
    print(dumps(list_superalphas(config, limit=args.limit)))
    return 0


def cmd_superalpha_plan(args: argparse.Namespace) -> int:
    config = _config()
    variants = generate_variants(config)
    enqueued = enqueue_variants(config, variants, limit=args.limit)
    print(dumps({"variants": len(variants), "enqueued": enqueued}))
    return 0


def cmd_superalpha_ready(args: argparse.Namespace) -> int:
    config = _config()
    with connection(config) as conn:
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT id, alpha_id, region, delay, universe, selection, combo, score, "
                "reason, rationale, expected FROM superalpha_variants "
                "WHERE status = 'READY' ORDER BY score DESC LIMIT ?",
                (args.limit,),
            ).fetchall()
        ]
    print(dumps(rows))
    return 0


def cmd_superalpha_status(args: argparse.Namespace) -> int:
    config = _config()
    with connection(config) as conn:
        variants = [dict(row) for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM superalpha_variants GROUP BY status"
        )]
        supers = [dict(row) for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM superalphas GROUP BY status"
        )]
    print(dumps({
        "variants": variants,
        "superalphas": supers,
        "submitted_today": daily_submission_count(config),
    }))
    return 0


def cmd_superalpha_run(args: argparse.Namespace) -> int:
    config = _config()
    payload = build_superalpha_payload(
        args.selection,
        args.combo,
        region=args.region,
        delay=args.delay,
        universe=args.universe,
        neutralization=args.neutralization,
        decay=args.decay,
        truncation=args.truncation,
        selection_limit=args.limit,
        component_activation=args.component_activation,
        test_period=args.test_period,
    )
    details = simulate_superalpha(
        config, payload, poll_seconds=args.poll_seconds, max_wait=args.max_wait
    )
    if not details:
        print(dumps({"error": "SuperAlpha simulation failed or timed out"}))
        return 1
    print(dumps({"id": details.get("id"), "status": details.get("status"), "is": details.get("is")}))
    return 0


def cmd_agent_run(args: argparse.Namespace) -> int:
    config = _config()
    if args.payload_file:
        with open(args.payload_file, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    else:
        payload = _parse_json(args.payload_json)
    result = AgentRunner(config).run(args.name, payload, timeout=args.timeout)
    if result is None:
        print("Agent did not return parseable JSON", file=sys.stderr)
        return 1
    print(dumps(result))
    return 0


def cmd_agent_list(args: argparse.Namespace) -> int:
    config = _config()
    agents_dir = config.root / ".opencode" / "agents"
    names = sorted(path.stem for path in agents_dir.glob("*.md")) if agents_dir.exists() else []
    print(dumps({"agents": names, "enabled": bool(config.get("agents.enabled", False))}))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wq", description="WQ Alpha Factory")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize database and directories")
    p_init.set_defaults(func=cmd_init)

    p_auth = sub.add_parser("auth", help="Authentication helpers")
    auth_sub = p_auth.add_subparsers(dest="auth_command", required=True)
    p_auth_check = auth_sub.add_parser("check", help="Check login and print account summary")
    p_auth_check.set_defaults(func=cmd_auth_check)

    p_sim = sub.add_parser("simulate", help="Enqueue one or more simulations")
    p_sim.add_argument("--expression", action="append", help="Expression (repeat for batch)")
    p_sim.add_argument("--expressions-file", help="File with one expression per line")
    p_sim.add_argument("--settings-json", help="JSON object with settings overrides")
    p_sim.add_argument("--region")
    p_sim.add_argument("--universe")
    p_sim.add_argument("--delay", type=int)
    p_sim.add_argument("--neutralization")
    p_sim.add_argument("--decay", type=float)
    p_sim.add_argument("--truncation", type=float)
    p_sim.add_argument("--direction-id")
    p_sim.add_argument("--hypothesis-id")
    p_sim.add_argument("--exploration", action="store_true")
    p_sim.set_defaults(func=cmd_simulate)

    p_worker = sub.add_parser("worker", help="Run workers")
    worker_sub = p_worker.add_subparsers(dest="worker_command", required=True)
    p_worker_sim = worker_sub.add_parser("sim", help="Run simulation worker")
    p_worker_sim.add_argument("--concurrency", type=int, default=None)
    p_worker_sim.add_argument("--once", action="store_true", help="Process available jobs and exit")
    p_worker_sim.add_argument("--max-jobs", type=int, default=None)
    p_worker_sim.set_defaults(func=cmd_worker_sim)

    p_worker_check = worker_sub.add_parser("check", help="Run check worker")
    p_worker_check.add_argument("--concurrency", type=int, default=2)
    p_worker_check.add_argument("--once", action="store_true")
    p_worker_check.add_argument("--max-jobs", type=int, default=None)
    p_worker_check.set_defaults(func=cmd_worker_check)

    p_worker_submit = worker_sub.add_parser("submit", help="Run submit worker")
    p_worker_submit.add_argument("--once", action="store_true")
    p_worker_submit.add_argument("--max-jobs", type=int, default=None)
    p_worker_submit.set_defaults(func=cmd_worker_submit)

    p_check = sub.add_parser("check", help="Enqueue a platform check for an alpha")
    p_check.add_argument("alpha_id", help="Local alpha id or platform alpha id")
    p_check.add_argument("--tag", help="Optional idempotency tag to force a fresh check")
    p_check.set_defaults(func=cmd_check)

    p_requeue = sub.add_parser("requeue-checks", help="Re-enqueue checks lost to timeouts")
    p_requeue.add_argument("--min-sharpe", type=float, default=1.0)
    p_requeue.set_defaults(func=cmd_requeue_checks)

    p_submit = sub.add_parser("submit", help="Enqueue a submission (dry-run by default)")
    p_submit.add_argument("alpha_id", help="Local alpha id or platform alpha id")
    p_submit.add_argument("--confirm", action="store_true", help="Actually submit (irreversible)")
    p_submit.set_defaults(func=cmd_submit)

    p_eval = sub.add_parser("evaluation", help="Evaluation commands")
    eval_sub = p_eval.add_subparsers(dest="eval_command", required=True)
    p_eval_show = eval_sub.add_parser("show", help="Show the latest evaluation")
    p_eval_show.add_argument("alpha_id", help="Local alpha id or platform alpha id")
    p_eval_show.set_defaults(func=cmd_evaluation_show)
    p_eval_diagnose = eval_sub.add_parser("diagnose", help="Ask the Evaluator agent to diagnose an alpha")
    p_eval_diagnose.add_argument("alpha_id", help="Local alpha id or platform alpha id")
    p_eval_diagnose.add_argument("--save", action="store_true", help="Save the diagnosis as a lesson")
    p_eval_diagnose.set_defaults(func=cmd_evaluation_diagnose)

    p_job = sub.add_parser("job", help="Job queue commands")
    job_sub = p_job.add_subparsers(dest="job_command", required=True)
    p_job_list = job_sub.add_parser("list", help="List jobs")
    p_job_list.add_argument("--status")
    p_job_list.add_argument("--limit", type=int, default=50)
    p_job_list.set_defaults(func=cmd_job_list)
    p_job_status = job_sub.add_parser("status", help="Show a job and its events")
    p_job_status.add_argument("job_id")
    p_job_status.set_defaults(func=cmd_job_status)
    p_job_wait = job_sub.add_parser("wait", help="Wait for a job to finish (human/script use)")
    p_job_wait.add_argument("job_id")
    p_job_wait.add_argument("--timeout", type=float, default=7200)
    p_job_wait.add_argument("--interval", type=float, default=5)
    p_job_wait.set_defaults(func=cmd_job_wait)

    p_alpha = sub.add_parser("alpha", help="Alpha commands")
    alpha_sub = p_alpha.add_subparsers(dest="alpha_command", required=True)
    p_alpha_list = alpha_sub.add_parser("list", help="List local alphas")
    p_alpha_list.add_argument("--status")
    p_alpha_list.add_argument("--limit", type=int, default=50)
    p_alpha_list.set_defaults(func=cmd_alpha_list)
    p_alpha_show = alpha_sub.add_parser("show", help="Show a local alpha")
    p_alpha_show.add_argument("alpha_id")
    p_alpha_show.set_defaults(func=cmd_alpha_show)
    p_alpha_import = alpha_sub.add_parser("import", help="Import an existing platform alpha into the local DB")
    p_alpha_import.add_argument("platform_alpha_id")
    p_alpha_import.set_defaults(func=cmd_alpha_import)

    p_status = sub.add_parser("status", help="Show system status")
    p_status.set_defaults(func=cmd_status)

    p_concurrency = sub.add_parser("concurrency", help="LLM concurrency status")
    concurrency_sub = p_concurrency.add_subparsers(dest="concurrency_command", required=True)
    p_concurrency_status = concurrency_sub.add_parser("status", help="Show the dynamic concurrency state")
    p_concurrency_status.set_defaults(func=cmd_concurrency_status)

    p_config = sub.add_parser("config", help="Configuration commands")
    config_sub = p_config.add_subparsers(dest="config_command", required=True)
    p_config_show = config_sub.add_parser("show", help="Show redacted configuration")
    p_config_show.set_defaults(func=cmd_config_show)
    p_config_set = config_sub.add_parser("set", help="Set a config value in config/local.yaml")
    p_config_set.add_argument("key", help="Dotted key, e.g. agents.max_concurrent_requests")
    p_config_set.add_argument("value")
    p_config_set.add_argument("--restart", action="store_true", help="Restart wq-factory after writing")
    p_config_set.set_defaults(func=cmd_config_set)

    p_run = sub.add_parser("run", help="Run the autonomy controller")
    p_run.add_argument("--once", action="store_true", help="Run one scheduler tick and exit")
    p_run.add_argument("--dry-run", action="store_true", help="Plan but do not enqueue jobs")
    p_run.add_argument("--no-workers", action="store_true", help="Do not start worker threads")
    p_run.set_defaults(func=cmd_run)

    p_pause = sub.add_parser("pause", help="Pause the scheduler")
    p_pause.set_defaults(func=cmd_pause)
    p_resume = sub.add_parser("resume", help="Resume the scheduler")
    p_resume.set_defaults(func=cmd_resume)

    p_direction = sub.add_parser("direction", help="Direction state machine")
    direction_sub = p_direction.add_subparsers(dest="direction_command", required=True)
    p_dir_list = direction_sub.add_parser("list", help="List directions")
    p_dir_list.add_argument("--status")
    p_dir_list.set_defaults(func=cmd_direction_list)
    p_dir_create = direction_sub.add_parser("create", help="Create a direction")
    p_dir_create.add_argument("--region", default="USA")
    p_dir_create.add_argument("--delay", type=int, default=1)
    p_dir_create.add_argument("--universe", default="TOP3000")
    p_dir_create.add_argument("--dataset-family", default="fundamental")
    p_dir_create.add_argument("--target-pyramid", action="append")
    p_dir_create.add_argument("--target-theme", action="append")
    p_dir_create.add_argument("--hypothesis-family")
    p_dir_create.add_argument("--thesis")
    p_dir_create.add_argument("--exploration", action="store_true")
    p_dir_create.add_argument("--activate", action="store_true")
    p_dir_create.set_defaults(func=cmd_direction_create)
    p_dir_show = direction_sub.add_parser("show", help="Show a direction")
    p_dir_show.add_argument("direction_id")
    p_dir_show.set_defaults(func=cmd_direction_show)
    p_dir_switch = direction_sub.add_parser("switch", help="Switch the active direction")
    p_dir_switch.add_argument("direction_id", nargs="?")
    p_dir_switch.add_argument("--reason", default="manual")
    p_dir_switch.set_defaults(func=cmd_direction_switch)

    p_sched = sub.add_parser("scheduler", help="Scheduler status")
    sched_sub = p_sched.add_subparsers(dest="scheduler_command", required=True)
    p_sched_status = sched_sub.add_parser("status")
    p_sched_status.add_argument("--dry-run", action="store_true")
    p_sched_status.set_defaults(func=cmd_scheduler_status)

    p_prefilter = sub.add_parser("prefilter", help="Apply the low-quality prefilter to simulated alphas")
    p_prefilter.add_argument("--limit", type=int, default=100)
    p_prefilter.set_defaults(func=cmd_prefilter)

    p_budget = sub.add_parser("budget", help="Show daily budget status")
    p_budget.set_defaults(func=cmd_budget)

    p_sub_status = sub.add_parser("submission", help="Submission policy status")
    sub_status_sub = p_sub_status.add_subparsers(dest="submission_command", required=True)
    p_sub_status = sub_status_sub.add_parser("status")
    p_sub_status.set_defaults(func=cmd_submission_status)

    p_alerts = sub.add_parser("alerts", help="Show recent alerts")
    p_alerts.add_argument("--limit", type=int, default=50)
    p_alerts.set_defaults(func=cmd_alerts)

    p_health = sub.add_parser("health", help="System health checks")
    health_sub = p_health.add_subparsers(dest="health_command", required=True)
    p_health_check = health_sub.add_parser("check", help="Run a health check")
    p_health_check.add_argument("--agent", action="store_true", help="Also run the wq-doctor agent")
    p_health_check.add_argument("--fix", action="store_true", help="Apply safe automatic fixes")
    p_health_check.set_defaults(func=cmd_health_check)
    p_health_rules = health_sub.add_parser(
        "rules", help="Platform documentation rule freshness"
    )
    p_health_rules.add_argument("--refresh", action="store_true")
    p_health_rules.set_defaults(func=cmd_health_rules)

    p_llm = sub.add_parser("llm", help="LLM peak/off-peak pricing schedule")
    llm_sub = p_llm.add_subparsers(dest="llm_command", required=True)
    p_llm_status = llm_sub.add_parser("status")
    p_llm_status.set_defaults(func=cmd_llm_status)

    p_director = sub.add_parser("director", help="Strategy Director runtime state")
    director_sub = p_director.add_subparsers(dest="director_command", required=True)
    p_director_status = director_sub.add_parser("status")
    p_director_status.set_defaults(func=cmd_director_status)

    p_quota = sub.add_parser("quota", help="Show simulation quota from the last simulation")
    p_quota.add_argument("--history", action="store_true")
    p_quota.add_argument("--limit", type=int, default=20)
    p_quota.add_argument(
        "--sync",
        action="store_true",
        help="Reconcile data/QUOTA_HOLD and write data/quota_state.json",
    )
    p_quota.set_defaults(func=cmd_quota)

    p_report = sub.add_parser("report", help="Generate reports")
    report_sub = p_report.add_subparsers(dest="report_command", required=True)
    p_report_daily = report_sub.add_parser("daily", help="Generate the daily report")
    p_report_daily.add_argument("--date", help="YYYY-MM-DD (default: today)")
    p_report_daily.set_defaults(func=cmd_report_daily)
    p_report_cycle = report_sub.add_parser("cycle", help="Generate a report for the last quota cycle")
    p_report_cycle.set_defaults(func=cmd_report_cycle)
    p_report_direction = report_sub.add_parser("direction", help="Generate a direction report")
    p_report_direction.add_argument("direction_id")
    p_report_direction.set_defaults(func=cmd_report_direction)
    p_report_weekly = report_sub.add_parser("weekly", help="Generate the weekly report")
    p_report_weekly.add_argument("--end-date", help="YYYY-MM-DD (default: today)")
    p_report_weekly.set_defaults(func=cmd_report_weekly)
    p_report_monthly = report_sub.add_parser("monthly", help="Generate the monthly report")
    p_report_monthly.add_argument("--year-month", help="YYYY-MM (default: current)")
    p_report_monthly.set_defaults(func=cmd_report_monthly)
    p_report_list = report_sub.add_parser("list", help="List generated reports")
    p_report_list.add_argument("--limit", type=int, default=50)
    p_report_list.set_defaults(func=cmd_report_list)
    p_report_search = report_sub.add_parser("search", help="Search generated reports")
    p_report_search.add_argument("query")
    p_report_search.add_argument("--limit", type=int, default=20)
    p_report_search.set_defaults(func=cmd_report_search)
    p_report_curate = report_sub.add_parser("curate", help="Run the Knowledge Curator agent on a day's facts")
    p_report_curate.add_argument("--date", help="YYYY-MM-DD (default: today)")
    p_report_curate.set_defaults(func=cmd_report_curate)

    p_note = sub.add_parser("note", help="Record lessons, highlights and ideas")
    note_sub = p_note.add_subparsers(dest="note_command", required=True)
    for name, func, extra in (
        ("lesson", cmd_note_lesson, "remediation"),
        ("highlight", cmd_note_highlight, "replication"),
        ("idea", cmd_note_idea, "rationale"),
    ):
        p_note_item = note_sub.add_parser(name, help=f"Record a {name}")
        p_note_item.add_argument("--title", required=True)
        p_note_item.add_argument("--description", required=True)
        p_note_item.add_argument("--category", default="general")
        p_note_item.add_argument("--scope", default="global")
        p_note_item.add_argument("--scope-id")
        p_note_item.add_argument("--tag", action="append")
        if extra == "remediation":
            p_note_item.add_argument("--remediation")
        elif extra == "replication":
            p_note_item.add_argument("--replication")
        else:
            p_note_item.add_argument("--rationale")
            p_note_item.add_argument("--priority", type=int, default=100)
        p_note_item.set_defaults(func=func)

    p_python = sub.add_parser("python", help="Generate, validate and submit Python alphas")
    python_sub = p_python.add_subparsers(dest="python_command", required=True)

    p_python_validate = python_sub.add_parser("validate", help="Validate a Python @alpha module")
    p_python_validate.add_argument("--file")
    p_python_validate.add_argument("--code")
    p_python_validate.add_argument("--lookback", type=int)
    p_python_validate.add_argument("--no-smoke", action="store_true")
    p_python_validate.set_defaults(func=cmd_python_validate)

    p_python_generate = python_sub.add_parser("generate", help="Generate a Python alpha from an idea")
    p_python_generate.add_argument("--idea", required=True)
    p_python_generate.add_argument("--dataset-id")
    p_python_generate.add_argument("--region", default="USA")
    p_python_generate.add_argument("--delay", type=int, default=1)
    p_python_generate.add_argument("--universe", default="TOP3000")
    p_python_generate.add_argument("--neutralization", default="INDUSTRY")
    p_python_generate.add_argument("--decay", type=int, default=0)
    p_python_generate.add_argument("--truncation", type=float, default=0.08)
    p_python_generate.add_argument("--max-fields", type=int, default=20)
    p_python_generate.add_argument("--max-attempts", type=int, default=2)
    p_python_generate.add_argument("--source-alpha-id")
    p_python_generate.add_argument("--source-expression")
    p_python_generate.add_argument("--submit", action="store_true")
    p_python_generate.set_defaults(func=cmd_python_generate)

    p_python_submit = python_sub.add_parser("submit", help="Submit a validated Python alpha")
    p_python_submit.add_argument("--file")
    p_python_submit.add_argument("--code")
    p_python_submit.add_argument("--region", default="USA")
    p_python_submit.add_argument("--delay", type=int, default=1)
    p_python_submit.add_argument("--universe", default="TOP3000")
    p_python_submit.add_argument("--neutralization", default="INDUSTRY")
    p_python_submit.add_argument("--decay", type=int, default=0)
    p_python_submit.add_argument("--truncation", type=float, default=0.08)
    p_python_submit.add_argument("--lookback", type=int)
    p_python_submit.add_argument("--no-smoke", action="store_true")
    p_python_submit.set_defaults(func=cmd_python_submit)

    p_themes = sub.add_parser("themes", help="Active BRAIN themes and matching")
    themes_sub = p_themes.add_subparsers(dest="themes_command", required=True)
    p_themes_list = themes_sub.add_parser("list", help="List active themes")
    p_themes_list.add_argument("--region")
    p_themes_list.add_argument("--delay", type=int)
    p_themes_list.add_argument("--on", help="Date YYYY-MM-DD; defaults to today")
    p_themes_list.set_defaults(func=cmd_themes_list)
    p_themes_match = themes_sub.add_parser("match", help="Check whether settings match a theme")
    p_themes_match.add_argument("--region", default="USA")
    p_themes_match.add_argument("--delay", type=int, default=1)
    p_themes_match.add_argument("--universe", default="TOP3000")
    p_themes_match.add_argument("--neutralization", default="SLOW_AND_FAST")
    p_themes_match.add_argument("--dataset")
    p_themes_match.set_defaults(func=cmd_themes_match)
    p_themes_discover = themes_sub.add_parser(
        "discover", help="Read current theme ids from the platform via sampled alphas"
    )
    p_themes_discover.add_argument("--region")
    p_themes_discover.add_argument("--limit", type=int, default=6)
    p_themes_discover.set_defaults(func=cmd_themes_discover)

    p_research = sub.add_parser("research", help="Platform docs and external paper research")
    research_sub = p_research.add_subparsers(dest="research_command", required=True)
    p_research_docs = research_sub.add_parser("docs", help="Search bundled platform documentation")
    p_research_docs.add_argument("query")
    p_research_docs.add_argument("--limit", type=int, default=10)
    p_research_docs.set_defaults(func=cmd_research_docs)
    p_research_doc = research_sub.add_parser("doc", help="Read a platform document by id")
    p_research_doc.add_argument("document_id")
    p_research_doc.set_defaults(func=cmd_research_doc)
    p_research_matrix = research_sub.add_parser("matrix", help="Scan dataset × region opportunities")
    p_research_matrix.add_argument("--regions", help="Comma-separated regions, e.g. USA,EUR,GLB")
    p_research_matrix.add_argument("--max-pairs", type=int, default=8)
    p_research_matrix.add_argument("--min-coverage", type=float, default=0.5)
    p_research_matrix.add_argument("--max-alpha-count", type=int, default=None)
    p_research_matrix.add_argument("--limit", type=int, default=30)
    p_research_matrix.add_argument("--save", action="store_true", help="Save top rows as ideas")
    p_research_matrix.set_defaults(func=cmd_research_matrix)
    p_research_notes = research_sub.add_parser("notes", help="List persistent research notes")
    p_research_notes.add_argument("--limit", type=int, default=20)
    p_research_notes.set_defaults(func=cmd_research_notes)

    p_research_brief = research_sub.add_parser("brief", help="Build a research brief and optionally run agents")
    p_research_brief.add_argument("--dataset-id", required=True)
    p_research_brief.add_argument("--region", default="USA")
    p_research_brief.add_argument("--delay", type=int, default=1)
    p_research_brief.add_argument("--universe", default="TOP3000")
    p_research_brief.add_argument("--query", help="Docs/papers search query; defaults to dataset name")
    p_research_brief.add_argument("--max-fields", type=int, default=30)
    p_research_brief.add_argument("--max-papers", type=int, default=5)
    p_research_brief.add_argument("--agents", action="store_true", help="Run Scout/Hypothesis/Engineer")
    p_research_brief.add_argument("--save", action="store_true", help="Save results as ideas")
    p_research_brief.add_argument("--submit", action="store_true", help="Enqueue valid variants for simulation")
    p_research_brief.add_argument("--max-submit", type=int, default=8)
    p_research_brief.add_argument("--neutralization", default="NONE")
    p_research_brief.set_defaults(func=cmd_research_brief)

    p_platform_datasets = research_sub.add_parser(
        "platform-datasets", help="Filtered platform dataset search via wqb"
    )
    p_platform_datasets.add_argument("--region", default="USA")
    p_platform_datasets.add_argument("--delay", type=int, default=1)
    p_platform_datasets.add_argument("--universe", default="TOP3000")
    p_platform_datasets.add_argument("--category")
    p_platform_datasets.add_argument("--search")
    p_platform_datasets.add_argument("--theme", action="store_true", default=None)
    p_platform_datasets.add_argument("--min-coverage", type=float)
    p_platform_datasets.add_argument("--max-alpha-count", type=int)
    p_platform_datasets.add_argument("--limit", type=int, default=20)
    p_platform_datasets.set_defaults(func=cmd_research_platform_datasets)

    p_platform_fields = research_sub.add_parser(
        "platform-fields", help="Filtered platform field search via wqb"
    )
    p_platform_fields.add_argument("--region", default="USA")
    p_platform_fields.add_argument("--delay", type=int, default=1)
    p_platform_fields.add_argument("--universe", default="TOP3000")
    p_platform_fields.add_argument("--search")
    p_platform_fields.add_argument("--dataset-id")
    p_platform_fields.add_argument("--type", default="MATRIX")
    p_platform_fields.add_argument("--min-coverage", type=float)
    p_platform_fields.add_argument("--limit", type=int, default=50)
    p_platform_fields.set_defaults(func=cmd_research_platform_fields)

    p_platform_alphas = research_sub.add_parser(
        "platform-alphas", help="Filter platform alpha history via wqb"
    )
    p_platform_alphas.add_argument("--status", default="UNSUBMITTED")
    p_platform_alphas.add_argument("--region")
    p_platform_alphas.add_argument("--delay", type=int)
    p_platform_alphas.add_argument("--universe")
    p_platform_alphas.add_argument("--min-sharpe", type=float)
    p_platform_alphas.add_argument("--min-fitness", type=float)
    p_platform_alphas.add_argument("--max-turnover", type=float)
    p_platform_alphas.add_argument("--order", default="-dateCreated")
    p_platform_alphas.add_argument("--limit", type=int, default=20)
    p_platform_alphas.set_defaults(func=cmd_research_platform_alphas)

    p_research_discover = research_sub.add_parser(
        "discover", help="Find datasets from an idea, forum post or paper"
    )
    p_research_discover.add_argument("--idea")
    p_research_discover.add_argument("--query")
    p_research_discover.add_argument("--region", default="USA")
    p_research_discover.add_argument("--delay", type=int, default=1)
    p_research_discover.add_argument("--universe", default="TOP3000")
    p_research_discover.add_argument("--limit", type=int, default=10)
    p_research_discover.set_defaults(func=cmd_research_discover)

    p_research_batch = research_sub.add_parser(
        "batch", help="Generate and prune a deterministic batch of expressions"
    )
    p_research_batch.add_argument("--dataset-id", required=True)
    p_research_batch.add_argument("--region", default="USA")
    p_research_batch.add_argument("--delay", type=int, default=1)
    p_research_batch.add_argument("--universe", default="TOP3000")
    p_research_batch.add_argument("--neutralization", default="SLOW_AND_FAST")
    p_research_batch.add_argument("--max-fields", type=int, default=30)
    p_research_batch.add_argument("--limit", type=int, default=10)
    p_research_batch.add_argument("--pool-size", type=int, default=240)
    p_research_batch.add_argument("--per-field", type=int, default=4)
    p_research_batch.add_argument("--per-family", type=int, default=3)
    p_research_batch.add_argument("--per-pattern", type=int, default=2)
    p_research_batch.add_argument("--save", action="store_true", help="Add the batch as candidates")
    p_research_batch.set_defaults(func=cmd_research_batch)

    p_research_generate = research_sub.add_parser(
        "generate",
        help="Generate research-conditioned candidates with the fixed generator library",
    )
    p_research_generate.add_argument(
        "--dataset-id",
        action="append",
        help="Platform dataset id (repeatable). Omit when using --idea discovery.",
    )
    p_research_generate.add_argument(
        "--idea",
        default="",
        help="Researcher idea. Discovers platform datasets and compiles a parameterized template.",
    )
    p_research_generate.add_argument("--dataset-limit", type=int, default=3)
    p_research_generate.add_argument(
        "--no-llm",
        action="store_true",
        help="Use the fixed generator library even when --idea is provided",
    )
    p_research_generate.add_argument("--region", default="USA")
    p_research_generate.add_argument("--delay", type=int, default=1)
    p_research_generate.add_argument("--universe", default="TOP3000")
    p_research_generate.add_argument(
        "--generator",
        action="append",
        choices=GENERATOR_NAMES,
        help="Generator to run (repeatable). Default: the library defaults.",
    )
    p_research_generate.add_argument("--limit", type=int, default=8)
    p_research_generate.add_argument("--max-fields", type=int, default=30)
    p_research_generate.add_argument(
        "--focus-field",
        action="append",
        help="Field id from the current research context (repeatable)",
    )
    p_research_generate.add_argument(
        "--seed-expression",
        action="append",
        help="Research seed expression (best/near-miss/hypothesis) to mutate",
    )
    p_research_generate.add_argument("--rationale", default="")
    p_research_generate.add_argument("--priority", type=int, default=None)
    p_research_generate.add_argument("--windows", default="", help="Comma-separated windows")
    p_research_generate.add_argument(
        "--extended-groups",
        action="store_true",
        help="Use region-specific pv13/sta1/sta2 groups (may be unavailable)",
    )
    p_research_generate.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the generated batch without enqueueing it",
    )
    p_research_generate.set_defaults(func=cmd_research_generate)

    p_research_datasets = research_sub.add_parser(
        "datasets", help="List platform datasets for a region/delay/universe"
    )
    p_research_datasets.add_argument("--region", default="USA")
    p_research_datasets.add_argument("--delay", type=int, default=1)
    p_research_datasets.add_argument("--universe", default="TOP3000")
    p_research_datasets.add_argument("--search", default=None)
    p_research_datasets.add_argument("--limit", type=int, default=50)
    p_research_datasets.set_defaults(func=cmd_research_datasets)

    p_research_generators = research_sub.add_parser(
        "generators", help="List the fixed generator catalog"
    )
    p_research_generators.set_defaults(func=cmd_research_generators)

    p_research_generator_feedback = research_sub.add_parser(
        "generator-feedback", help="Show recent generator/template yield"
    )
    p_research_generator_feedback.add_argument("--days", type=int, default=30)
    p_research_generator_feedback.add_argument("--limit", type=int, default=5000)
    p_research_generator_feedback.set_defaults(func=cmd_research_generator_feedback)

    p_research_forum = research_sub.add_parser("forum", help="Search BRAIN forum ideas")
    p_research_forum.add_argument("--query", required=True)
    p_research_forum.add_argument("--max-results", type=int, default=8)
    p_research_forum.set_defaults(func=cmd_research_forum)

    p_research_history = research_sub.add_parser("history", help="Show previously generated factor families")
    p_research_history.add_argument("--dataset-id")
    p_research_history.add_argument("--limit", type=int, default=50)
    p_research_history.set_defaults(func=cmd_research_history)

    p_research_feedback = research_sub.add_parser("feedback", help="Show backtest/check feedback for a dataset")
    p_research_feedback.add_argument("--dataset-id", required=True)
    p_research_feedback.add_argument("--limit", type=int, default=50)
    p_research_feedback.set_defaults(func=cmd_research_feedback)

    p_research_fields = research_sub.add_parser("fields", help="Scan data fields in a dataset")
    p_research_fields.add_argument("--dataset-id", required=True)
    p_research_fields.add_argument("--region", default="USA")
    p_research_fields.add_argument("--delay", type=int, default=1)
    p_research_fields.add_argument("--universe", default="TOP3000")
    p_research_fields.add_argument("--data-type", default="MATRIX")
    p_research_fields.add_argument("--limit", type=int, default=50)
    p_research_fields.set_defaults(func=cmd_research_fields)

    p_research_arxiv = research_sub.add_parser("arxiv", help="Search arXiv papers")
    p_research_arxiv.add_argument("query")
    p_research_arxiv.add_argument("--max-results", type=int, default=10)
    p_research_arxiv.add_argument("--category", default="q-fin.*", help="arXiv category filter; empty for all")
    p_research_arxiv.add_argument("--save", action="store_true", help="Save papers as ideas")
    p_research_arxiv.add_argument("--priority", type=int, default=50)
    p_research_arxiv.set_defaults(func=cmd_research_arxiv)

    p_research_forum_local = research_sub.add_parser("forum-local", help="Local BRAIN forum corpus")
    forum_sub = p_research_forum_local.add_subparsers(dest="forum_command", required=True)
    p_forum_import = forum_sub.add_parser("import", help="Import a forum corpus directory with index.jsonl")
    p_forum_import.add_argument("path")
    p_forum_import.add_argument("--limit", type=int)
    p_forum_import.set_defaults(func=cmd_research_forum_import)
    p_forum_search = forum_sub.add_parser("search", help="Search local forum posts")
    p_forum_search.add_argument("query")
    p_forum_search.add_argument("--limit", type=int, default=5)
    p_forum_search.set_defaults(func=cmd_research_forum_search)
    p_forum_stats = forum_sub.add_parser("stats", help="Show local forum corpus stats")
    p_forum_stats.set_defaults(func=cmd_research_forum_stats)
    p_forum_promote = forum_sub.add_parser("promote", help="Promote relevant forum posts to ideas")
    p_forum_promote.add_argument("query")
    p_forum_promote.add_argument("--limit", type=int, default=3)
    p_forum_promote.set_defaults(func=cmd_research_forum_promote)
    p_research_papers = research_sub.add_parser("papers", help="Paper library: arXiv, OpenAlex, local PDFs")
    papers_sub = p_research_papers.add_subparsers(dest="papers_command", required=True)
    p_papers_search = papers_sub.add_parser("search", help="Search the local paper library (use --network for arXiv/OpenAlex)")
    p_papers_search.add_argument("query")
    p_papers_search.add_argument("--limit", type=int, default=5)
    p_papers_search.add_argument("--network", action="store_true", help="Also query arXiv/OpenAlex/CrossRef")
    p_papers_search.set_defaults(func=cmd_research_papers_search)
    p_papers_ingest = papers_sub.add_parser("ingest", help="Ingest a local paper (PDF, DOCX, EPUB, HTML, MD, TXT, RTF) or directory")
    p_papers_ingest.add_argument("path")
    p_papers_ingest.set_defaults(func=cmd_research_papers_ingest)
    p_papers_list = papers_sub.add_parser("list", help="List stored papers")
    p_papers_list.add_argument("--limit", type=int, default=20)
    p_papers_list.add_argument("--source", choices=["arxiv", "openalex", "crossref", "local"])
    p_papers_list.set_defaults(func=cmd_research_papers_list)
    p_papers_promote = papers_sub.add_parser("promote", help="Promote relevant papers to ideas")
    p_papers_promote.add_argument("--dataset-id", required=True)
    p_papers_promote.add_argument("--query")
    p_papers_promote.add_argument("--region", default="USA")
    p_papers_promote.add_argument("--delay", type=int, default=1)
    p_papers_promote.add_argument("--universe", default="TOP3000")
    p_papers_promote.add_argument("--limit", type=int, default=3)
    p_papers_promote.set_defaults(func=cmd_research_papers_promote)

    p_spc = sub.add_parser("spc", help="Systematic Prediction Challenge commands")
    spc_sub = p_spc.add_subparsers(dest="spc_command", required=True)

    p_spc_models = spc_sub.add_parser("models", help="List SPC model ids")
    p_spc_models.set_defaults(func=cmd_spc_models)

    p_spc_list = spc_sub.add_parser("list", help="List my SPC submissions")
    p_spc_list.add_argument("--limit", type=int, default=50)
    p_spc_list.set_defaults(func=cmd_spc_list)

    p_spc_reweight = spc_sub.add_parser(
        "reweight", help="Bulk-set weights (skips probe- test residue)"
    )
    p_spc_reweight.add_argument("--weight", type=float, required=True)
    p_spc_reweight.add_argument(
        "--only-zero", action="store_true", help="Only touch prompts currently at weight 0"
    )
    p_spc_reweight.add_argument(
        "--min-weight", type=float, default=None, help="Only touch prompts at or above this weight"
    )
    p_spc_reweight.set_defaults(func=cmd_spc_reweight)

    p_spc_probe = spc_sub.add_parser(
        "probe", help="Set a small weight on zero-weight prompts so they run"
    )
    p_spc_probe.add_argument("--weight", type=float, default=0.02)
    p_spc_probe.add_argument("--limit", type=int, default=12)
    p_spc_probe.set_defaults(func=cmd_spc_probe)

    p_spc_review = spc_sub.add_parser(
        "review", help="Rank prompts by platform status and suggest weights"
    )
    p_spc_review.add_argument("--target-weight", type=float, default=0.10)
    p_spc_review.add_argument("--max-picks", type=int, default=5)
    p_spc_review.add_argument(
        "--skip-runs", action="store_true", help="Skip per-submission run counts"
    )
    p_spc_review.set_defaults(func=cmd_spc_review)

    p_spc_status = spc_sub.add_parser("status", help="Local SPC registry and board")
    p_spc_status.add_argument("--board")
    p_spc_status.add_argument("--limit", type=int, default=20)
    p_spc_status.set_defaults(func=cmd_spc_status)

    p_spc_design = spc_sub.add_parser("design", help="Design prompts with the LLM")
    p_spc_design.add_argument("--count", type=int, default=3)
    p_spc_design.add_argument("--theme")
    p_spc_design.add_argument("--universe")
    p_spc_design.add_argument("--model-family")
    p_spc_design.add_argument("--frequency", default="daily")
    p_spc_design.add_argument("--max-attempts", type=int, default=2)
    p_spc_design.add_argument("--out")
    p_spc_design.set_defaults(func=cmd_spc_design)

    p_spc_submit = spc_sub.add_parser("submit", help="Submit one SPC prompt")
    p_spc_submit.add_argument("--file", help="JSON spec file")
    p_spc_submit.add_argument("--name")
    p_spc_submit.add_argument("--prompt")
    p_spc_submit.add_argument("--prompt-file")
    p_spc_submit.add_argument("--sample")
    p_spc_submit.add_argument("--sample-file")
    p_spc_submit.add_argument("--model-family")
    p_spc_submit.add_argument("--frequency", default="daily")
    p_spc_submit.add_argument("--weight", type=float, default=0.0)
    p_spc_submit.add_argument("--thesis")
    p_spc_submit.add_argument("--dry-run", action="store_true")
    p_spc_submit.set_defaults(func=cmd_spc_submit)

    p_spc_weight = spc_sub.add_parser("weight", help="Set submission weight")
    p_spc_weight.add_argument("submission_id")
    p_spc_weight.add_argument("--weight", type=float, required=True)
    p_spc_weight.set_defaults(func=cmd_spc_weight)

    p_spc_disable = spc_sub.add_parser("disable", help="Set weight to 0")
    p_spc_disable.add_argument("submission_id")
    p_spc_disable.set_defaults(func=cmd_spc_disable)

    p_spc_board = spc_sub.add_parser("board", help="Monthly SPC leaderboard")
    p_spc_board.add_argument("--board", help="YYYYMM")
    p_spc_board.add_argument("--limit", type=int, default=50)
    p_spc_board.set_defaults(func=cmd_spc_board)

    p_spc_me = spc_sub.add_parser("me", help="My SPC rank")
    p_spc_me.add_argument("--board")
    p_spc_me.set_defaults(func=cmd_spc_me)

    p_superalpha = sub.add_parser("superalpha", help="SuperAlpha commands")
    superalpha_sub = p_superalpha.add_subparsers(dest="superalpha_command", required=True)
    p_sa_sync = superalpha_sub.add_parser("sync", help="Sync submitted ACTIVE alphas")
    p_sa_sync.add_argument("--status", default="ACTIVE")
    p_sa_sync.add_argument("--region", default="USA")
    p_sa_sync.add_argument("--delay", type=int, default=1)
    p_sa_sync.add_argument("--universe", default="TOP3000")
    p_sa_sync.set_defaults(func=cmd_superalpha_sync)
    p_sa_list = superalpha_sub.add_parser("list", help="List local SuperAlphas")
    p_sa_list.add_argument("--limit", type=int, default=20)
    p_sa_list.set_defaults(func=cmd_superalpha_list)
    p_sa_plan = superalpha_sub.add_parser("plan", help="Generate and enqueue SuperAlpha variants")
    p_sa_plan.add_argument("--limit", type=int, default=6)
    p_sa_plan.set_defaults(func=cmd_superalpha_plan)
    p_sa_status = superalpha_sub.add_parser("status", help="Show SuperAlpha workflow status")
    p_sa_status.set_defaults(func=cmd_superalpha_status)
    p_sa_ready = superalpha_sub.add_parser("ready", help="List check-passed SuperAlpha candidates")
    p_sa_ready.add_argument("--limit", type=int, default=20)
    p_sa_ready.set_defaults(func=cmd_superalpha_ready)
    p_sa_run = superalpha_sub.add_parser("run", help="Run a SuperAlpha simulation")
    p_sa_run.add_argument("--selection", default="own && (turnover < 0.3) && (operator_count < 10)")
    p_sa_run.add_argument("--combo", default="combo_a(alpha)")
    p_sa_run.add_argument("--region", default="USA")
    p_sa_run.add_argument("--delay", type=int, default=1)
    p_sa_run.add_argument("--universe", default="TOP3000")
    p_sa_run.add_argument("--neutralization", default="SECTOR")
    p_sa_run.add_argument("--decay", type=int, default=6)
    p_sa_run.add_argument("--truncation", type=float, default=0.01)
    p_sa_run.add_argument("--limit", type=int, default=20)
    p_sa_run.add_argument("--component-activation", choices=["IS", "OS"], default="IS")
    p_sa_run.add_argument("--test-period", default="P2Y")
    p_sa_run.add_argument("--poll-seconds", type=int, default=10)
    p_sa_run.add_argument("--max-wait", type=int, default=900)
    p_sa_run.set_defaults(func=cmd_superalpha_run)

    p_osmosis = sub.add_parser("osmosis", help="Osmosis allocation maintenance")
    osmosis_sub = p_osmosis.add_subparsers(dest="osmosis_command", required=True)
    p_osmosis_status = osmosis_sub.add_parser(
        "status", help="Live compliance check of the current allocation"
    )
    p_osmosis_status.set_defaults(func=cmd_osmosis_status)
    p_osmosis_plan = osmosis_sub.add_parser(
        "plan", help="Compute the target allocation without writing it"
    )
    p_osmosis_plan.set_defaults(func=cmd_osmosis_plan)
    p_osmosis_maintain = osmosis_sub.add_parser(
        "maintain", help="Repair the allocation and top the points up"
    )
    p_osmosis_maintain.add_argument(
        "--dry-run", action="store_true", help="Print the plan without PATCHing the platform"
    )
    p_osmosis_maintain.add_argument(
        "--no-report", action="store_true", help="Do not write reports/osmosis/<date>.md"
    )
    p_osmosis_maintain.set_defaults(func=cmd_osmosis_maintain)

    p_agent = sub.add_parser("agent", help="Agent team commands")
    agent_sub = p_agent.add_subparsers(dest="agent_command", required=True)
    p_agent_list = agent_sub.add_parser("list", help="List agent definitions")
    p_agent_list.set_defaults(func=cmd_agent_list)
    p_agent_run = agent_sub.add_parser("run", help="Run an agent headlessly")
    p_agent_run.add_argument("name", help="Agent name, e.g. wq-engineer")
    p_agent_run.add_argument("--payload-json", help="JSON context")
    p_agent_run.add_argument("--payload-file", help="JSON context file")
    p_agent_run.add_argument("--timeout", type=int, default=None)
    p_agent_run.set_defaults(func=cmd_agent_run)

    p_knowledge = sub.add_parser("knowledge", help="Knowledge base commands")
    knowledge_sub = p_knowledge.add_subparsers(dest="knowledge_command", required=True)
    p_knowledge_list = knowledge_sub.add_parser("list", help="List knowledge entries")
    p_knowledge_list.add_argument("--type", choices=["lesson", "highlight", "idea"], default="lesson")
    p_knowledge_list.add_argument("--limit", type=int, default=50)
    p_knowledge_list.set_defaults(func=cmd_knowledge_list)

    p_ideas = sub.add_parser("ideas", help="Idea tracking commands")
    ideas_sub = p_ideas.add_subparsers(dest="ideas_command", required=True)
    p_ideas_list = ideas_sub.add_parser("list", help="List ideas with linked outcomes")
    p_ideas_list.add_argument("--outcome")
    p_ideas_list.add_argument("--scope")
    p_ideas_list.add_argument("--limit", type=int, default=50)
    p_ideas_list.set_defaults(func=cmd_ideas_list)
    p_ideas_link = ideas_sub.add_parser("link", help="Link ideas to candidates/alphas")
    p_ideas_link.set_defaults(func=cmd_ideas_link)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except PlatformError as exc:
        print(f"Platform error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
