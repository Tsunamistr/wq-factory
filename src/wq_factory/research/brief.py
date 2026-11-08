"""Research brief: platform metadata + docs + papers -> agents -> ideas."""

from __future__ import annotations

from typing import Any

from ..agents.service import run_engineer, run_explorer, run_hypothesis, run_scout
from ..config import Config
from ..db.connection import connection, row_to_dict
from ..db.knowledge import add_idea
from ..db.research_notes import get_note, recent_notes
from ..expressions.arity import (
    build_specs,
    normalize_known_named_params,
    normalize_named_params,
    validate_arity,
)
from ..expressions.validate import identifiers, validate_fields
from ..jobs.service import submit_batch
from ..logging import get_logger
from ..platform.client import PlatformClient
from ..policies.direction import get_active_direction
from ..policies.pools import expression_fields
from ..utils.json import dumps
from .papers import promote_papers_to_ideas, search_local_papers, search_papers
from .docs import search_documents
from .feedback import dataset_feedback, exploration_feedback
from .fields import scan_fields
from .forum import search_forum
from .forum_local import forum_stats, search_forum_local
from .history import factor_history, saturated_families
from .themes import theme_context, themed_neutralization
from .operators import operator_reference

logger = get_logger("research.brief")


def _find_dataset(config: Config, dataset_id: str, region: str, delay: int, universe: str) -> dict[str, Any] | None:
    client = PlatformClient.from_config(config)
    payload = client.get_datasets(instrument_type="EQUITY", region=region, delay=delay, universe=universe)
    for dataset in payload.get("results") or []:
        if dataset.get("id") == dataset_id:
            return dataset
    return None


def _recent_failures(config: Config, region: str, dataset_id: str, limit: int = 8) -> list[dict[str, Any]]:
    pattern = f"%{dataset_id}%"
    with connection(config) as conn:
        rows = conn.execute(
            """
            SELECT a.expression, e.tier, e.reason, e.sharpe, e.fitness, e.turnover
            FROM evaluations e JOIN alphas a ON a.id = e.alpha_id
            WHERE e.tier = 'C' AND a.expression LIKE ?
            ORDER BY e.created_at DESC
            LIMIT ?
            """,
            (pattern, limit),
        ).fetchall()
    return [row_to_dict(row) for row in rows]


def _compact_note(
    note: dict[str, Any] | None,
    compact: bool,
    short: bool = False,
) -> dict[str, Any] | None:
    if not note:
        return note
    if not compact:
        return note
    summary_limit = 250 if short else 500
    family_limit = 3 if short else 5
    question_limit = 2 if short else 3
    return {
        "dataset_id": note.get("dataset_id"),
        "region": note.get("region"),
        "cycle_count": note.get("cycle_count"),
        "best_sharpe": note.get("best_sharpe"),
        "best_fitness": note.get("best_fitness"),
        "summary": str(note.get("summary") or "")[:summary_limit],
        "tried_families": (note.get("tried_families") or [])[:family_limit],
        "open_questions": (note.get("open_questions") or [])[:question_limit],
    }


def _compact_feedback(feedback: dict[str, Any], compact: bool) -> dict[str, Any]:
    if not compact:
        return feedback
    trimmed = dict(feedback)
    trimmed["recent"] = (feedback.get("recent") or [])[:5]
    trimmed["best"] = (feedback.get("best") or [])[:3]
    return trimmed


def _compact_forum(posts: list[dict[str, Any]], compact: bool) -> list[dict[str, Any]]:
    if not compact:
        return posts
    return [
        {
            "title": post.get("title"),
            "topic": post.get("topic"),
            "date": post.get("date"),
            "votes": post.get("votes"),
            "url": post.get("url"),
            "snippet": str(post.get("snippet") or "")[:500],
        }
        for post in posts[:3]
    ]


def _compact_direction(direction: dict[str, Any] | None) -> dict[str, Any] | None:
    if not direction:
        return None
    keys = (
        "id",
        "region",
        "delay",
        "universe",
        "dataset_family",
        "hypothesis_family",
        "thesis",
        "target_pyramids",
        "target_themes",
    )
    return {key: direction.get(key) for key in keys if direction.get(key) is not None}


def build_context(
    config: Config,
    *,
    dataset_id: str,
    dataset_ids: list[str] | None = None,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    query: str | None = None,
    max_fields: int = 30,
    max_papers: int = 5,
    direction: dict[str, Any] | None = None,
) -> dict[str, Any]:
    dataset_ids = dataset_ids or [dataset_id]
    compact = bool(config.get("research.context_compact", True))
    datasets = []
    all_fields = []
    for current_id in dataset_ids:
        dataset = _find_dataset(config, current_id, region, delay, universe)
        if dataset:
            datasets.append(dataset)
        all_fields.extend(
            scan_fields(
                config,
                dataset_id=current_id,
                region=region,
                delay=delay,
                universe=universe,
                limit=max(max_fields, int(config.get("research.brief_all_fields_limit", 120))),
            )
        )
    dataset = datasets[0] if datasets else {"id": dataset_id}
    # Deduplicate by field id and keep the best-scoring fields.
    by_id = {field["id"]: field for field in all_fields}
    all_fields = sorted(by_id.values(), key=lambda item: item.get("score", 0), reverse=True)
    fields = all_fields[:max_fields]
    search_text = query or (dataset or {}).get("name") or dataset_id
    docs = search_documents(config, search_text, limit=3 if compact else 5)
    category = str((dataset or {}).get("category") or "")
    subcategory = str((dataset or {}).get("subcategory") or "")
    field_hint = " ".join(
        str(field.get("description") or "")[:80] for field in fields[:2]
    )
    paper_query = " ".join(part for part in (search_text, category, subcategory, field_hint) if part)
    local_only = bool(config.get("research.local_only", True))
    try:
        papers = search_local_papers(config, paper_query, max_results=max_papers)
        if not papers and not local_only:
            papers = search_papers(config, paper_query, max_results=max_papers)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Paper search failed: %s", exc)
        papers = []
    try:
        forum_posts = search_forum_local(config, search_text, limit=5)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Local forum search failed: %s", exc)
        forum_posts = []
    if not forum_posts and not local_only:
        try:
            forum_posts = search_forum(config, search_text, max_results=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Forum search failed: %s", exc)
            forum_posts = []
    operators: list[str] = []
    operator_catalog: list[dict[str, Any]] = []
    try:
        operator_catalog = PlatformClient.from_config(config).get_operators()
        operators = [str(item.get("name")) for item in operator_catalog if item.get("name")]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Operator catalog fetch failed: %s", exc)
    operator_names = set(operators)
    history = factor_history(
        config,
        operator_names,
        limit=10 if compact else 15,
        dataset_id=dataset_id,
    )
    saturated = saturated_families(history)
    return {
        "direction": _compact_direction(direction),
        "dataset": dataset or {"id": dataset_id},
        "datasets": datasets,
        "dataset_ids": dataset_ids,
        "region": region,
        "delay": delay,
        "universe": universe,
        "fields": fields,
        "all_field_ids": [field["id"] for field in all_fields],
        "recent_failures": _recent_failures(config, region, dataset_id),
        "feedback": _compact_feedback(dataset_feedback(config, dataset_id), compact),
        "exploration_feedback": exploration_feedback(config, limit=5 if compact else 8),
        "research_note": _compact_note(
            get_note(config, dataset_id, region, delay, universe), compact
        ),
        "recent_research_notes": [
            _compact_note(note, True, short=True)
            for note in recent_notes(config, limit=2 if compact else 3)
        ],
        "factor_history": history,
        "saturated_families": saturated,
        "active_themes": theme_context(
            config,
            region=region,
            delay=delay,
            universe=universe,
            settings={
                "region": region,
                "delay": delay,
                "universe": universe,
                "neutralization": (
                    themed_neutralization(
                        config,
                        region,
                        delay,
                        universe,
                        current=str(
                            config.get("research.brief_neutralization", "SLOW_AND_FAST")
                        ),
                    )
                    or str(config.get("research.brief_neutralization", "SLOW_AND_FAST"))
                ),
            },
            dataset_id=dataset_id,
        ),
        "theme_guidance": [
            "Active themes multiply the Quality Factor; matching settings are worth a priority boost.",
            "Prefer a theme neutralization only when it still makes economic sense for the signal.",
            "MATCHES_THEMES is confirmed by the platform after simulation, not by this local calendar.",
        ],
        "construction_patterns": [
            {"name": "conditional/regime", "operators": ["trade_when", "if_else"]},
            {"name": "group neutralization", "operators": ["group_rank", "group_zscore", "group_neutralize"]},
            {"name": "residualization", "operators": ["ts_regression", "vector_neut"]},
            {"name": "event driven", "operators": ["ts_delta", "ts_av_diff", "days_from_last_change"]},
            {"name": "term structure", "operators": ["ts_delta", "ts_zscore"]},
            {"name": "dispersion/agreement", "operators": ["ts_std_dev", "divide", "subtract"]},
            {"name": "nonlinear shaping", "operators": ["hump", "winsorize", "rank", "power"]},
        ],
        "novelty_guidance": [
            "Do not repeat expressions whose structural family is in saturated_families.",
            "Prefer mutating factor_history entries that are closest to passing.",
            "If revisiting a family, change the field family or operator structure, not just the window.",
        ],
        "platform_docs": docs,
        "papers": papers,
        "forum_posts": _compact_forum(forum_posts, compact),
        "forum_corpus": forum_stats(config),
        "known_operators": operators or [
            "rank",
            "ts_rank",
            "ts_zscore",
            "ts_mean",
            "ts_delta",
            "ts_std_dev",
            "group_rank",
            "group_zscore",
            "group_neutralize",
        ],
        "operator_reference": operator_reference(operator_catalog),
    }


def run_brief(
    config: Config,
    *,
    dataset_id: str,
    dataset_ids: list[str] | None = None,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    query: str | None = None,
    max_fields: int = 30,
    max_papers: int = 5,
    agents: bool = False,
    explore: bool = True,
    save: bool = False,
    submit: bool = False,
    max_submit: int = 8,
    neutralization: str = "NONE",
    direction: dict[str, Any] | None = None,
) -> dict[str, Any]:
    dataset_ids = dataset_ids or [dataset_id]
    context = build_context(
        config,
        dataset_id=dataset_id,
        dataset_ids=dataset_ids,
        region=region,
        delay=delay,
        universe=universe,
        query=query,
        max_fields=max_fields,
        max_papers=max_papers,
        direction=direction,
    )
    result: dict[str, Any] = {"context": context}
    if agents:
        scout = run_scout(config, context)
        result["scout"] = scout
        explorations: list[dict[str, Any]] = []
        if explore:
            explorer = run_explorer(config, {**context, "scout": scout})
            result["explorer"] = explorer
            explorations = [
                item for item in (explorer or {}).get("explorations") or [] if isinstance(item, dict)
            ]
            if explorations:
                extra_dataset_ids: list[str] = []
                for item in explorations:
                    for dataset in item.get("dataset_ids") or []:
                        value = str(dataset)
                        if value and value not in dataset_ids and value not in extra_dataset_ids:
                            extra_dataset_ids.append(value)
                extra_fields: list[dict[str, Any]] = []
                for extra_id in extra_dataset_ids[:2]:
                    try:
                        extra_fields.extend(
                            scan_fields(
                                config,
                                dataset_id=extra_id,
                                region=region,
                                delay=delay,
                                universe=universe,
                                limit=max_fields,
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Exploration field scan failed for %s: %s", extra_id, exc)
                if extra_fields:
                    context["exploration_fields"] = extra_fields
                    context["exploration_dataset_ids"] = extra_dataset_ids[:2]
                    known = list(context.get("all_field_ids") or [])
                    for field in extra_fields:
                        field_id = field.get("id")
                        if field_id and field_id not in known:
                            known.append(field_id)
                    context["all_field_ids"] = known
        hypothesis = run_hypothesis(
            config,
            {**context, "scout": scout, "explorations": explorations},
        )
        result["hypotheses"] = hypothesis
        engineer = run_engineer(
            config,
            {**context, "hypotheses": hypothesis, "explorations": explorations},
        )
        if engineer:
            allowed_fields = set(context.get("all_field_ids") or [])
            allowed_operators = set(context.get("known_operators") or [])
            try:
                operator_specs = build_specs(PlatformClient.from_config(config).get_operators())
            except Exception:  # noqa: BLE001
                operator_specs = {}
            valid_variants = []
            invalid_variants = []
            for variant in engineer.get("variants") or []:
                expression = variant.get("expression") if isinstance(variant, dict) else None
                if not expression:
                    continue
                expression = (
                    normalize_named_params(str(expression), operator_specs)
                    if operator_specs
                    else normalize_known_named_params(str(expression))
                )
                variant = dict(variant)
                variant["expression"] = expression
                unknown = validate_fields(expression, allowed_fields, allowed_operators)
                arity_errors = validate_arity(expression, operator_specs) if operator_specs else []
                if unknown or arity_errors:
                    variant["unknown_tokens"] = unknown
                    variant["arity_errors"] = arity_errors
                    invalid_variants.append(variant)
                else:
                    operator_count = len(identifiers(expression) & allowed_operators)
                    field_count = len(expression_fields(expression, allowed_operators))
                    variant["operator_count"] = operator_count
                    variant["field_count"] = field_count
                    # Simpler variants are simulated first: they are cheaper,
                    # more robust, and more likely to fit Power Pool limits.
                    variant["priority"] = (
                        40 if operator_count <= 6 and field_count <= 3 else 60
                    )
                    valid_variants.append(variant)
            engineer["variants"] = valid_variants
            engineer["invalid_variants"] = invalid_variants
        result["engineer"] = engineer

    if save:
        result["idea_ids"] = _save_brief(config, result, dataset_id, region, delay, universe)

    if submit:
        engineer = result.get("engineer") or {}
        expressions = [
            str(variant.get("expression"))
            for variant in engineer.get("variants") or []
            if variant.get("expression")
        ][:max_submit]
        if expressions:
            direction = get_active_direction(config)
            direction_id = None
            if (
                direction
                and direction.get("region") == region
                and int(direction.get("delay", -1)) == int(delay)
                and direction.get("universe") == universe
            ):
                direction_id = direction["id"]
            job_id, alphas = submit_batch(
                config,
                expressions,
                {
                    "region": region,
                    "delay": delay,
                    "universe": universe,
                    "neutralization": neutralization,
                },
                direction_id=direction_id,
            )
            result["submission"] = {
                "job_id": job_id,
                "alpha_ids": [alpha.get("id") for alpha in alphas],
                "count": len(alphas),
            }
        else:
            result["submission"] = {"job_id": None, "alpha_ids": [], "count": 0}
    return result


def _save_brief(
    config: Config,
    result: dict[str, Any],
    dataset_id: str,
    region: str,
    delay: int,
    universe: str,
) -> list[str]:
    idea_ids: list[str] = []
    context = result.get("context") or {}
    sources = {
        "dataset_id": dataset_id,
        "docs": [str(item.get("title") or item.get("id")) for item in (context.get("platform_docs") or [])],
        "papers": [str(item.get("title") or item.get("id")) for item in (context.get("papers") or [])],
        "forum": [str(item.get("title") or item.get("id")) for item in (context.get("forum_posts") or [])],
        "field_count": len(context.get("fields") or []),
        "evaluated": ((context.get("feedback") or {}).get("metrics") or {}).get("evaluated"),
    }
    scout = result.get("scout") or {}
    explorer = result.get("explorer") or {}
    for exploration in explorer.get("explorations") or []:
        title = str(exploration.get("thesis") or "exploration")[:200]
        idea_ids.append(
            add_idea(
                config,
                title=title,
                description=dumps(exploration)[:2000],
                scope="exploration",
                scope_id=f"{region}:{dataset_id}",
                rationale="Explorer direction aimed at a mechanism missing from the portfolio.",
                priority=int(exploration.get("priority") or 10),
                evidence={
                    "dataset_id": dataset_id,
                    "dataset_ids": exploration.get("dataset_ids"),
                    "region": region,
                    "delay": delay,
                    "universe": universe,
                },
                sources=sources,
            )
        )
    for direction in scout.get("directions") or []:
        title = str(direction.get("thesis") or direction.get("dataset_family") or "direction")[:200]
        idea_ids.append(
            add_idea(
                config,
                title=title,
                description=dumps(direction)[:2000],
                scope="brief_direction",
                scope_id=f"{region}:{dataset_id}",
                rationale="Scout direction from platform docs, dataset metadata and papers.",
                priority=int(direction.get("priority") or 20),
                evidence={"dataset_id": dataset_id, "region": region, "delay": delay, "universe": universe},
                sources=sources,
            )
        )
    hypotheses = (result.get("hypotheses") or {}).get("hypotheses") or []
    for hypothesis in hypotheses:
        title = str(hypothesis.get("thesis") or "hypothesis")[:200]
        idea_ids.append(
            add_idea(
                config,
                title=title,
                description=dumps(hypothesis)[:2000],
                scope="brief_hypothesis",
                scope_id=f"{region}:{dataset_id}",
                rationale="Hypothesis generated from grounded research context.",
                priority=30,
                evidence={"dataset_id": dataset_id, "region": region, "delay": delay, "universe": universe},
                sources=sources,
            )
        )
    engineer = result.get("engineer") or {}
    for variant in engineer.get("variants") or []:
        expression = variant.get("expression")
        if not expression:
            continue
        idea_ids.append(
            add_idea(
                config,
                title=str(expression)[:200],
                description=dumps(variant)[:2000],
                scope="brief_expression",
                scope_id=f"{region}:{dataset_id}",
                rationale="Engineer expression generated from a grounded hypothesis.",
                priority=40,
                evidence={"dataset_id": dataset_id, "region": region, "delay": delay, "universe": universe},
                sources=sources,
            )
        )
    promote_papers_to_ideas(
        config,
        context.get("papers") or [],
        dataset_id=dataset_id,
        region=region,
        delay=delay,
        universe=universe,
        limit=3,
        query=str((context.get("dataset") or {}).get("name") or ""),
    )
    return idea_ids
