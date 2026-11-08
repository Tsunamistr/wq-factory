"""Minimal per-agent tool registry for the direct LLM backend."""

from __future__ import annotations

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
}

ALLOWED_TOOLS: dict[str, list[str]] = {
    "wq-scout": ["get_datasets", "get_datafields", "get_operators", "search_docs", "search_forum", "search_papers", "get_factor_history", "find_datasets_for_idea"],
    "wq-explorer": ["get_datasets", "get_datafields", "get_operators", "search_docs", "search_forum", "search_papers", "get_factor_history", "get_feedback"],
    "wq-hypothesis": ["get_factor_history", "get_feedback", "search_docs", "search_papers", "find_datasets_for_idea"],
    "wq-engineer": ["get_operators", "get_datafields", "validate_expression", "get_factor_history", "find_datasets_for_idea"],
    "wq-python-engineer": ["get_operators", "get_datafields", "search_docs", "get_factor_history", "validate_python_alpha"],
    "wq-evaluator": [],
    "wq-auditor": ["get_feedback", "get_factor_history"],
    "wq-curator": [],
    "wq-doctor": [],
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
        try:
            _SPECS_CACHE[key] = build_specs(PlatformClient.from_config(config).get_operators())
        except Exception:  # noqa: BLE001
            _SPECS_CACHE[key] = {}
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
    raise ValueError(f"Unknown tool: {name}")


def tools_for_agent(agent_name: str) -> list[dict[str, Any]]:
    names = ALLOWED_TOOLS.get(agent_name, [])
    return [TOOL_SPECS[name] for name in names if name in TOOL_SPECS]
