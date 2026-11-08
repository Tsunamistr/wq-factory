"""Extract English platform search terms from a researcher idea.

Platform dataset/field metadata is English.  A pure regex extraction works for
English ideas, but a Chinese idea yields no keywords and falls back to
unrelated top-ranked datasets.  This module asks the small ``wq-idea-keywords``
agent for 3-5 English search terms when needed, with a deterministic fallback.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ..config import Config
from ..logging import get_logger
from ..platform.cache import read_cache, write_cache
from .dataset_finder import keywords_from_text

logger = get_logger("research.idea_keywords")

_CACHE_TTL = 86400.0
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _\-]{1,48}$")
_CJK = re.compile(r"[\u3400-\u9fff]")


def has_cjk(text: str) -> bool:
    return bool(_CJK.search(str(text or "")))


def _cache_key(idea: str) -> str:
    digest = hashlib.sha1(str(idea or "").encode("utf-8")).hexdigest()[:16]
    return f"idea_keywords_{digest}.json"


def _clean_keywords(values: list[Any], limit: int) -> list[str]:
    result: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if not text or not _TOKEN.match(text):
            continue
        if text.lower() not in {item.lower() for item in result}:
            result.append(text)
        if len(result) >= limit:
            break
    return result


def extract_search_keywords(
    config: Config,
    idea: str,
    *,
    max_keywords: int = 5,
) -> list[str]:
    """Return English search terms for a Chinese/mixed-language idea."""
    idea = str(idea or "").strip()
    if not idea:
        return []
    limit = max(1, min(int(max_keywords), 8))
    deterministic = keywords_from_text(idea, max_keywords=limit)
    if deterministic and not has_cjk(idea):
        return deterministic[:limit]
    cache_dir = config.data_dir / "cache"
    cached = read_cache(cache_dir, _cache_key(idea), _CACHE_TTL)
    if isinstance(cached, list):
        cleaned = _clean_keywords(cached, limit)
        if cleaned:
            return cleaned
    keywords: list[str] = []
    try:
        from ..agents.service import run_idea_keywords

        result = run_idea_keywords(
            config,
            {
                "idea": idea[:2000],
                "max_keywords": limit,
                "instructions": (
                    "Return English search terms suitable for WorldQuant BRAIN "
                    "dataset and data-field search. Prefer concrete financial "
                    "terms: analyst, revision, earnings, surprise, sentiment, "
                    "news, momentum, quality, value, volatility, etc."
                ),
            },
        )
        if result:
            keywords = _clean_keywords(list(result.get("keywords") or []), limit)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Idea keyword agent failed: %s", exc)
    if not keywords:
        keywords = deterministic[:limit]
    if keywords:
        write_cache(cache_dir, _cache_key(idea), keywords)
    return keywords
