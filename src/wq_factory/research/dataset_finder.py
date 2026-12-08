"""Idea-first dataset discovery.

The factory used to be dataset-first: scan a fixed matrix, then generate
expressions. When the matrix pool was exhausted or in cooldown, research
stopped. This module goes the other way: take an idea (forum post, paper,
direction thesis), extract keywords, search platform data fields globally,
and rank the datasets that can express the idea.
"""

from __future__ import annotations

import math
import re
from typing import Any

from ..config import Config
from ..logging import get_logger
from ..platform.client import PlatformClient
from .forum_local import search_forum_local
from .papers import search_local_papers
from .themes import active_themes, theme_datasets

logger = get_logger("research.dataset_finder")

_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "this",
    "that",
    "into",
    "using",
    "based",
    "alpha",
    "alphas",
    "factor",
    "factors",
    "signal",
    "signals",
    "research",
    "market",
    "markets",
    "stock",
    "stocks",
    "return",
    "returns",
    "price",
    "prices",
    "data",
    "field",
    "fields",
    "dataset",
    "datasets",
    "worldquant",
    "brain",
    "quant",
    "trading",
    "strategy",
    "strategies",
    "analysis",
    "model",
    "models",
    "better",
    "improve",
    "improving",
}

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,}")


def keywords_from_text(text: str, max_keywords: int = 8) -> list[str]:
    words = [
        word.lower()
        for word in _WORD.findall(str(text or ""))
        if word.lower() not in _STOPWORDS
    ]
    counts: dict[str, int] = {}
    for word in words:
        counts[word] = counts.get(word, 0) + 1
    ordered = sorted(counts, key=lambda word: (-counts[word], -len(word)))
    return ordered[: max(1, max_keywords)]


def search_fields(
    config: Config,
    query: str,
    *,
    region: str,
    delay: int,
    universe: str,
    limit: int = 50,
    pages: int = 2,
) -> list[dict[str, Any]]:
    client = PlatformClient.from_config(config)
    results: list[dict[str, Any]] = []
    for page in range(max(1, pages)):
        try:
            payload = client.get_datafields(
                region=region,
                delay=delay,
                universe=universe,
                search=query,
                limit=limit,
                offset=page * limit,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Field search failed for %r: %s", query, exc)
            break
        batch = payload.get("results") or []
        results.extend(batch)
        if len(batch) < limit:
            break
    return results


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def rank_datasets(
    config: Config,
    fields: list[dict[str, Any]],
    *,
    idea: str,
    region: str,
    delay: int,
    universe: str,
    limit: int = 10,
) -> list[dict[str, Any]]:
    preferred = {
        str(item) for item in (config.get("research.preferred_datasets") or [])
    }
    preferred_boost = float(config.get("research.preferred_dataset_boost", 0.5))
    theme_boost = float(config.get("research.theme_dataset_boost", 0.5))
    theme_boost_map: dict[str, float] = {}
    for theme in active_themes(config, region=region, delay=delay):
        multiplier = max(1.0, _num(theme.get("multiplier"), 1.0))
        for dataset_id in theme_datasets(theme, region):
            key = str(dataset_id)
            theme_boost_map[key] = max(
                theme_boost_map.get(key, 0.0), theme_boost * multiplier
            )

    grouped: dict[str, dict[str, Any]] = {}
    for field in fields:
        dataset = field.get("dataset") or {}
        dataset_id = str(dataset.get("id") or field.get("dataset_id") or "")
        if not dataset_id:
            continue
        item = grouped.setdefault(
            dataset_id,
            {
                "dataset_id": dataset_id,
                "name": dataset.get("name") or dataset_id,
                "category": (field.get("category") or {}).get("name")
                if isinstance(field.get("category"), dict)
                else field.get("category"),
                "subcategory": (field.get("subcategory") or {}).get("name")
                if isinstance(field.get("subcategory"), dict)
                else field.get("subcategory"),
                "region": region,
                "delay": delay,
                "universe": universe,
                "fields": [],
                "coverage": [],
                "alpha_count": [],
                "user_count": [],
                "pyramid_multiplier": [],
                "types": set(),
            },
        )
        item["fields"].append(str(field.get("id") or ""))
        item["coverage"].append(_num(field.get("coverage")))
        item["alpha_count"].append(_num(field.get("alphaCount")))
        item["user_count"].append(_num(field.get("userCount")))
        item["pyramid_multiplier"].append(_num(field.get("pyramidMultiplier"), 1.0))
        item["types"].add(str(field.get("type") or ""))

    rows: list[dict[str, Any]] = []
    for item in grouped.values():
        fields_list = [field for field in item["fields"] if field]
        if not fields_list:
            continue
        coverage = sum(item["coverage"]) / max(1, len(item["coverage"]))
        alpha_count = sum(item["alpha_count"]) / max(1, len(item["alpha_count"]))
        user_count = sum(item["user_count"]) / max(1, len(item["user_count"]))
        pyramid = max(item["pyramid_multiplier"] or [1.0])
        types = item["types"]
        type_penalty = 0.0
        if "VECTOR" in types:
            type_penalty += 0.15
        if "GROUP" in types:
            type_penalty += 0.25
        score = (
            0.35 * min(coverage, 1.0)
            + 0.15 * min(len(fields_list) / 20.0, 1.0)
            + 0.15 * min(pyramid / 2.0, 1.0)
            - 0.15 * min(math.log1p(alpha_count) / 12.0, 1.0)
            - 0.05 * min(math.log1p(user_count) / 10.0, 1.0)
            - type_penalty
        )
        dataset_id = item["dataset_id"]
        if dataset_id in preferred:
            score += preferred_boost
        score += theme_boost_map.get(dataset_id, 0.0)
        rows.append(
            {
                "region": region,
                "delay": delay,
                "universe": universe,
                "dataset_id": dataset_id,
                "name": item["name"],
                "category": item["category"],
                "subcategory": item["subcategory"],
                "coverage": round(coverage, 4),
                "field_count": len(fields_list),
                "alpha_count": int(alpha_count),
                "user_count": int(user_count),
                "pyramid_multiplier": pyramid,
                "score": round(score, 4),
                "matched_fields": fields_list[:8],
                "idea": idea[:200],
                "source": "idea_first",
            }
        )
    rows.sort(key=lambda row: row["score"], reverse=True)
    return rows[: max(1, limit)]


def discover_from_text(
    config: Config,
    text: str,
    *,
    region: str,
    delay: int,
    universe: str,
    limit: int = 10,
    max_keywords: int = 4,
) -> list[dict[str, Any]]:
    keywords = keywords_from_text(text, max_keywords=max_keywords)
    if not keywords:
        return []
    fields: list[dict[str, Any]] = []
    seen: set[str] = set()
    for keyword in keywords:
        for field in search_fields(
            config,
            keyword,
            region=region,
            delay=delay,
            universe=universe,
        ):
            field_id = str(field.get("id") or "")
            if field_id and field_id not in seen:
                seen.add(field_id)
                fields.append(field)
    if not fields:
        return []
    return rank_datasets(
        config,
        fields,
        idea=text,
        region=region,
        delay=delay,
        universe=universe,
        limit=limit,
    )


def discover_from_forum(
    config: Config,
    query: str,
    *,
    region: str,
    delay: int,
    universe: str,
    limit: int = 10,
) -> list[dict[str, Any]]:
    posts = search_forum_local(config, query, limit=5)
    text = " ".join(
        f"{post.get('title') or ''} {post.get('snippet') or ''}" for post in posts
    )
    if not text.strip():
        return []
    return discover_from_text(
        config,
        text,
        region=region,
        delay=delay,
        universe=universe,
        limit=limit,
    )


def discover_from_papers(
    config: Config,
    query: str,
    *,
    region: str,
    delay: int,
    universe: str,
    limit: int = 10,
) -> list[dict[str, Any]]:
    papers = search_local_papers(config, query, max_results=5)
    text = " ".join(
        f"{paper.get('title') or ''} {paper.get('abstract') or ''}"
        for paper in papers
    )
    if not text.strip():
        return []
    return discover_from_text(
        config,
        text,
        region=region,
        delay=delay,
        universe=universe,
        limit=limit,
    )


def discover_for_direction(
    config: Config,
    direction: dict[str, Any] | None,
    *,
    region: str,
    delay: int,
    universe: str,
    limit: int = 10,
) -> list[dict[str, Any]]:
    query = " ".join(
        str(part)
        for part in (
            (direction or {}).get("thesis"),
            (direction or {}).get("dataset_family"),
            (direction or {}).get("hypothesis_family"),
            "alpha idea",
        )
        if part
    )
    rows = discover_from_forum(
        config,
        query,
        region=region,
        delay=delay,
        universe=universe,
        limit=limit,
    )
    if not rows:
        rows = discover_from_papers(
            config,
            query,
            region=region,
            delay=delay,
            universe=universe,
            limit=limit,
        )
    if not rows:
        rows = discover_from_text(
            config,
            query,
            region=region,
            delay=delay,
            universe=universe,
            limit=limit,
        )
    return rows
