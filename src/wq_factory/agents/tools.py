"""Minimal per-agent tool registry for the direct LLM backend."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from typing import Any, Callable

from ..config import Config
from ..expressions.arity import build_specs, normalize_named_params, validate_arity
from ..expressions.lint import lint_expression
from ..platform.client import PlatformClient
from ..research.docs import search_documents
from ..research.feedback import dataset_feedback
from ..research.fields import scan_fields
from ..research.forum_local import search_forum_local
from ..research.history import factor_history
from ..research.operators import local_operator_catalog
from ..research.papers import search_local_papers
from ..research.dataset_finder import discover_from_text
from ..python_alphas.validate import validate_python_alpha


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required or [],
            },
        },
    }


TOOL_SPECS: dict[str, dict[str, Any]] = {
    "get_datasets": _tool(
        "get_datasets",
        "List platform datasets for a region/delay/universe.",
        {
            "region": {"type": "string", "default": "USA"},
            "delay": {"type": "integer", "default": 1},
            "universe": {"type": "string", "default": "TOP3000"},
        },
    ),
    "get_datafields": _tool(
        "get_datafields",
        "List fields in a dataset, scored by coverage and low crowding.",
        {
            "dataset_id": {"type": "string"},
            "region": {"type": "string", "default": "USA"},
            "delay": {"type": "integer", "default": 1},
            "universe": {"type": "string", "default": "TOP3000"},
            "limit": {"type": "integer", "default": 20},
        },
        ["dataset_id"],
    ),
    "get_operators": _tool(
        "get_operators",
        "List platform operators with definitions. Pass names to fetch specific signatures.",
        {"names": {"type": "array", "items": {"type": "string"}}},
    ),
    "search_docs": _tool(
        "search_docs",
        "Search bundled platform documentation.",
        {"query": {"type": "string"}, "limit": {"type": "integer", "default": 5}},
        ["query"],
    ),
    "search_papers": _tool(
        "search_papers",
        "Search the local paper library only (uploaded PDFs/MD and cached metadata). No network access.",
        {"query": {"type": "string"}, "max_results": {"type": "integer", "default": 5}},
        ["query"],
    ),
    "search_forum": _tool(
        "search_forum",
        "Search the local BRAIN forum corpus only. No network access.",
        {"query": {"type": "string"}, "max_results": {"type": "integer", "default": 5}},
        ["query"],
    ),
    "get_factor_history": _tool(
        "get_factor_history",
        "Show previously generated factor families and outcomes.",
        {"dataset_id": {"type": "string"}, "limit": {"type": "integer", "default": 30}},
    ),
    "get_feedback": _tool(
        "get_feedback",
        "Show backtest/check failure counts and suggestions for a dataset.",
        {"dataset_id": {"type": "string"}},
        ["dataset_id"],
    ),
    "validate_expression": _tool(
        "validate_expression",
        "Check FASTEXPR syntax, parentheses, and operator arity.",
        {"expression": {"type": "string"}},
        ["expression"],
    ),
    "find_datasets_for_idea": _tool(
        "find_datasets_for_idea",
        "Find datasets that can implement an idea by searching platform data fields globally.",
        {
            "idea": {"type": "string"},
            "region": {"type": "string", "default": "USA"},
            "delay": {"type": "integer", "default": 1},
            "universe": {"type": "string", "default": "TOP3000"},
            "limit": {"type": "integer", "default": 8},
        },
        ["idea"],
    ),
    "validate_python_alpha": _tool(
        "validate_python_alpha",
        "Check a BRAIN Python @alpha module and run a local synthetic smoke test.",
        {"code": {"type": "string"}},
        ["code"],
    ),
    "generate_factor_candidates": _tool(
        "generate_factor_candidates",
        (
            "Expand research inputs into deterministic FASTEXPR candidates and enqueue "
            "them for simulation. If `idea` is provided, the tool discovers platform "
            "datasets and compiles the idea into a parameterized template; pass a "
            "natural-language hypothesis when you do not yet have concrete expressions. "
            "If you already have expressions, pass `seed_expressions` from hypotheses or "
            "near-miss variants, plus `focus_fields`. Do not generate random permutations. "
            "Fixed generators: first_order, first_order_param, group, trade_when, pair, "
            "group_compare, vector. The call is idempotent and records its source."
        ),
        {
            "dataset_id": {"type": "string"},
            "datasets": {"type": "array", "items": {"type": "string"}},
            "idea": {"type": "string"},
            "dataset_limit": {"type": "integer", "default": 3},
            "region": {"type": "string", "default": "USA"},
            "delay": {"type": "integer", "default": 1},
            "universe": {"type": "string", "default": "TOP3000"},
            "generators": {"type": "array", "items": {"type": "string"}},
            "limit": {"type": "integer", "default": 8},
            "focus_fields": {"type": "array", "items": {"type": "string"}},
            "seed_expressions": {"type": "array", "items": {"type": "string"}},
            "rationale": {"type": "string"},
            "extended_groups": {"type": "boolean", "default": False},
            "no_llm": {"type": "boolean", "default": False},
        },
        [],
    ),
    "get_quota_status": _tool(
        "get_quota_status",
        (
            "Return current simulation quota feedback: daily limit, used, remaining, "
            "platform remaining, cycle reset time, hold state and recommendation. "
            "Use this before bulk generation; if recommendation is hold/exhausted, do "
            "not enqueue more simulations."
        ),
        {},
        [],
    ),
    "query_db": _tool(
        "query_db",
        "Run one read-only SELECT against the factory SQLite database.",
        {
            "sql": {"type": "string"},
            "limit": {"type": "integer", "default": 20},
        },
        ["sql"],
    ),
    "tail_log": _tool(
        "tail_log",
        "Tail a systemd unit log (wq-factory, wq-dashboard, wq-health).",
        {
            "unit": {"type": "string", "default": "wq-factory"},
            "lines": {"type": "integer", "default": 80},
            "filter": {"type": "string"},
        },
    ),
    "get_job": _tool(
        "get_job",
        "Inspect one job by id, or list the most recent problematic jobs.",
        {
            "job_id": {"type": "string"},
            "limit": {"type": "integer", "default": 10},
        },
    ),
    "get_health_history": _tool(
        "get_health_history",
        "Recent health-check entries and doctor diagnoses.",
        {"limit": {"type": "integer", "default": 10}},
    ),
}

ALLOWED_TOOLS: dict[str, list[str]] = {
    "wq-scout": ["get_datasets", "get_datafields", "get_operators", "search_docs", "search_forum", "search_papers", "get_factor_history", "find_datasets_for_idea", "get_quota_status"],
    "wq-explorer": ["get_datasets", "get_datafields", "get_operators", "search_docs", "search_forum", "search_papers", "get_factor_history", "get_feedback", "get_quota_status"],
    "wq-hypothesis": ["get_factor_history", "get_feedback", "search_docs", "search_papers", "find_datasets_for_idea", "get_quota_status"],
    "wq-engineer": [
        "get_operators",
        "get_datafields",
        "validate_expression",
        "get_factor_history",
        "find_datasets_for_idea",
        "generate_factor_candidates",
        "get_quota_status",
    ],
    "wq-template": [],
    "wq-idea-keywords": [],
    "wq-director": ["get_quota_status", "get_factor_history"],
    "wq-python-engineer": ["get_operators", "get_datafields", "search_docs", "get_factor_history", "validate_python_alpha", "get_quota_status"],
    "wq-evaluator": [],
    "wq-auditor": ["get_feedback", "get_factor_history"],
    "wq-curator": [],
    "wq-doctor": [
        "get_quota_status",
        "query_db",
        "tail_log",
        "get_job",
        "get_health_history",
        "search_docs",
    ],
}


def _operator_names(config: Config) -> set[str]:
    try:
        return {
            str(item.get("name"))
            for item in PlatformClient.from_config(config).get_operators()
            if item.get("name")
        }
    except Exception:  # noqa: BLE001
        return set()


_SPECS_CACHE: dict[str, Any] = {}


def _operator_specs(config: Config):
    key = str(config.root)
    if key not in _SPECS_CACHE:
        operators: list[dict[str, Any]] = local_operator_catalog(config)
        if not operators:
            try:
                operators = PlatformClient.from_config(config).get_operators()
            except Exception:  # noqa: BLE001
                operators = []
        _SPECS_CACHE[key] = build_specs(operators) if operators else {}
    return _SPECS_CACHE[key]


def execute_tool(config: Config, name: str, arguments: dict[str, Any]) -> Any:
    if name == "get_datasets":
        client = PlatformClient.from_config(config)
        return client.get_datasets(
            region=arguments.get("region", "USA"),
            delay=int(arguments.get("delay", 1)),
            universe=arguments.get("universe", "TOP3000"),
        )
    if name == "get_datafields":
        return scan_fields(
            config,
            dataset_id=str(arguments["dataset_id"]),
            region=str(arguments.get("region", "USA")),
            delay=int(arguments.get("delay", 1)),
            universe=str(arguments.get("universe", "TOP3000")),
            limit=int(arguments.get("limit", 20)),
        )
    if name == "get_operators":
        client = PlatformClient.from_config(config)
        wanted = {str(item) for item in (arguments.get("names") or [])}
        return [
            {
                "name": item.get("name"),
                "category": item.get("category"),
                "definition": item.get("definition"),
                "description": item.get("description"),
            }
            for item in client.get_operators()
            if not wanted or str(item.get("name")) in wanted
        ]
    if name == "search_docs":
        return search_documents(config, str(arguments["query"]), limit=int(arguments.get("limit", 5)))
    if name == "search_papers":
        return search_local_papers(config, str(arguments["query"]), max_results=int(arguments.get("max_results", 5)))
    if name == "search_forum":
        return search_forum_local(config, str(arguments["query"]), limit=int(arguments.get("max_results", 5)))
    if name == "get_factor_history":
        return factor_history(
            config,
            _operator_names(config),
            limit=int(arguments.get("limit", 30)),
            dataset_id=arguments.get("dataset_id"),
        )
    if name == "get_feedback":
        return dataset_feedback(config, str(arguments["dataset_id"]))
    if name == "find_datasets_for_idea":
        return discover_from_text(
            config,
            str(arguments["idea"]),
            region=str(arguments.get("region", "USA")),
            delay=int(arguments.get("delay", 1)),
            universe=str(arguments.get("universe", "TOP3000")),
            limit=int(arguments.get("limit", 8)),
        )
    if name == "validate_python_alpha":
        return validate_python_alpha(str(arguments["code"]), run_smoke=True)
    if name == "validate_expression":
        expression = str(arguments["expression"])
        specs = _operator_specs(config)
        lint = lint_expression(expression)
        arity_errors = validate_arity(expression, specs) if specs else []
        normalized = normalize_named_params(expression, specs) if specs else expression
        return {
            "ok": lint.ok and not arity_errors,
            "errors": list(lint.errors) + arity_errors,
            "warnings": list(lint.warnings),
            "normalized": normalized,
        }
    if name == "get_quota_status":
        from ..policies import quota_feedback

        return quota_feedback.build_state(config)
    if name == "generate_factor_candidates":
        if not bool(config.get("research.generator_tool_enabled", True)):
            raise ValueError("generate_factor_candidates is disabled by configuration")
        idea = str(arguments.get("idea") or "").strip()
        dataset_ids = [
            str(item)
            for item in ([arguments.get("dataset_id")] + list(arguments.get("datasets") or []))
            if item
        ]
        dataset_ids = list(dict.fromkeys(dataset_ids))
        if idea:
            from ..research.idea_service import generate_from_idea

            return generate_from_idea(
                config,
                idea=idea,
                dataset_ids=dataset_ids or None,
                region=str(arguments.get("region", "USA")),
                delay=int(arguments.get("delay", 1)),
                universe=str(arguments.get("universe", "TOP3000")),
                limit=int(arguments.get("limit", 8)),
                dataset_limit=int(arguments.get("dataset_limit", 3)),
                generators=arguments.get("generators"),
                seed_expressions=arguments.get("seed_expressions"),
                extended_groups=arguments.get("extended_groups"),
                no_llm=bool(arguments.get("no_llm", False)),
            )
        if not dataset_ids:
            raise ValueError("generate_factor_candidates needs idea or dataset_id/datasets")
        from ..research.generator_service import generate_for_dataset

        target = int(arguments.get("limit", 8))
        selected_ids = dataset_ids[: max(1, target)]
        base, extra = divmod(max(1, target), len(selected_ids))
        results = [
            generate_for_dataset(
                config,
                dataset_id=dataset_id,
                region=str(arguments.get("region", "USA")),
                delay=int(arguments.get("delay", 1)),
                universe=str(arguments.get("universe", "TOP3000")),
                generators=arguments.get("generators"),
                limit=max(1, base + (1 if index < extra else 0)),
                focus_fields=arguments.get("focus_fields"),
                seed_expressions=arguments.get("seed_expressions"),
                rationale=str(arguments.get("rationale") or ""),
                extended_groups=arguments.get("extended_groups"),
            )
            for index, dataset_id in enumerate(selected_ids)
        ]
        if len(results) == 1:
            return results[0]
        return {
            "datasets": results,
            "generated": sum(int(item.get("generated") or 0) for item in results),
            "added": sum(int(item.get("added") or 0) for item in results),
            "items": [item for result in results for item in result.get("items", [])][:50],
        }
    if name == "query_db":
        return _query_db(config, str(arguments.get("sql") or ""), int(arguments.get("limit", 20)))
    if name == "tail_log":
        return _tail_log(
            str(arguments.get("unit", "wq-factory")),
            int(arguments.get("lines", 80)),
            arguments.get("filter"),
        )
    if name == "get_job":
        return _get_job(config, str(arguments.get("job_id") or ""), int(arguments.get("limit", 10)))
    if name == "get_health_history":
        return _get_health_history(config, int(arguments.get("limit", 10)))
    raise ValueError(f"Unknown tool: {name}")


def tools_for_agent(agent_name: str) -> list[dict[str, Any]]:
    names = ALLOWED_TOOLS.get(agent_name, [])
    return [TOOL_SPECS[name] for name in names if name in TOOL_SPECS]


_DB_BANNED = (
    "attach", "detach", "pragma", "insert", "update", "delete", "drop",
    "alter", "create", "vacuum", "replace", "reindex",
)


def _query_db(config: Config, sql: str, limit: int = 20) -> dict[str, Any]:
    """Run one read-only SELECT; rejects multiple statements and writes."""
    text = (sql or "").strip().rstrip(";")
    if not text:
        raise ValueError("sql is required")
    lowered = text.lower()
    if not lowered.startswith("select") and not lowered.startswith("with"):
        raise ValueError("only SELECT statements are allowed")
    if ";" in text:
        raise ValueError("only one statement is allowed")
    for banned in _DB_BANNED:
        if banned in lowered:
            raise ValueError(f"keyword not allowed: {banned}")
    uri = f"file:{config.db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(text).fetchmany(min(max(limit, 1), 50))
        return {"rows": [dict(row) for row in rows], "count": len(rows)}
    finally:
        conn.close()


def _tail_log(unit: str, lines: int = 80, filter_text: Any = None) -> dict[str, Any]:
    allowed = {"wq-factory", "wq-dashboard", "wq-health"}
    if unit not in allowed:
        raise ValueError(f"unit must be one of {sorted(allowed)}")
    result = subprocess.run(
        ["journalctl", "-u", unit, "--no-pager", "-n", str(min(max(lines, 1), 300)), "-o", "short-iso"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    output = result.stdout.splitlines()
    if filter_text:
        needle = str(filter_text).lower()
        output = [line for line in output if needle in line.lower()]
    return {"unit": unit, "lines": output}


def _get_job(config: Config, job_id: str, limit: int = 10) -> dict[str, Any]:
    from ..db.connection import connection

    with connection(config) as conn:
        if job_id:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return {"job": None}
            return {"job": dict(row)}
        rows = conn.execute(
            "SELECT id, job_type, status, attempt, max_attempts, error_message, "
            "created_at, started_at, next_poll_at FROM jobs "
            "WHERE status IN ('FAILED','DEAD_LETTER','RETRY') "
            "   OR (status IN ('RUNNING','WAITING_PLATFORM') AND started_at <= datetime('now','-2 hours')) "
            "ORDER BY created_at DESC LIMIT ?",
            (min(max(limit, 1), 50),),
        ).fetchall()
        return {"jobs": [dict(row) for row in rows]}


def _get_health_history(config: Config, limit: int = 10) -> dict[str, Any]:
    path = config.data_dir / "health" / "health.log"
    entries: list[dict[str, Any]] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines()[-min(max(limit, 1), 50):]:
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
    doctor_dir = config.data_dir / "health"
    doctors = sorted(doctor_dir.glob("doctor_*.json"), reverse=True)[:3]
    latest_doctors = []
    for file in doctors:
        try:
            latest_doctors.append({"file": file.name, **json.loads(file.read_text(encoding="utf-8"))})
        except (OSError, ValueError):
            continue
    return {"health": entries, "doctors": latest_doctors}
