"""Local BRAIN forum corpus.

The forum is often unreachable from the server (Cloudflare), so posts are
downloaded into ``papers/forum_*`` with an ``index.jsonl`` and one Markdown
file per post. This module imports them into SQLite with an FTS5 index and
serves local search results to the research agents.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from ..config import Config
from ..db.connection import connection, transaction
from ..db.knowledge import add_idea
from ..logging import get_logger
from ..utils.time import utc_now_iso
from .papers import _query_terms

logger = get_logger("research.forum_local")

_FRONT_MATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def _parse_post(path: Path, index_row: dict[str, Any]) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    meta: dict[str, Any] = {}
    body = text
    match = _FRONT_MATTER.match(text)
    if match:
        try:
            meta = yaml.safe_load(match.group(1)) or {}
        except yaml.YAMLError:
            meta = {}
        body = text[match.end():]
    source_id = str(meta.get("id") or index_row.get("id") or "").strip()
    if not source_id:
        return None
    title = str(meta.get("title") or index_row.get("title") or path.stem).strip()
    topic = str(meta.get("topic") or index_row.get("topic") or "").strip()
    created = str(meta.get("created_at") or index_row.get("date") or "").strip()
    updated = str(meta.get("updated_at") or "").strip()
    votes = meta.get("votes", index_row.get("votes"))
    comments = meta.get("comments", index_row.get("comments"))
    relevance = meta.get("relevance", index_row.get("relevance"))
    url = str(meta.get("url") or index_row.get("url") or "").strip()
    content = body.strip()
    if len(content) < 50:
        return None
    return {
        "id": f"forum:{source_id}",
        "source_id": source_id,
        "title": title,
        "topic": topic,
        "created_at": created,
        "updated_at": updated,
        "votes": int(votes) if votes is not None else None,
        "comments": int(comments) if comments is not None else None,
        "relevance": int(relevance) if relevance is not None else None,
        "url": url,
        "file_path": str(path),
        "content": content,
    }


def import_corpus(
    config: Config,
    directory: str | Path,
    *,
    limit: int | None = None,
) -> dict[str, int]:
    root = Path(directory).expanduser()
    index_path = root / "index.jsonl"
    if not index_path.exists():
        raise FileNotFoundError(f"forum index not found: {index_path}")
    imported = skipped = failed = 0
    now = utc_now_iso()
    with transaction(config) as conn:
        with index_path.open(encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, 1):
                if limit is not None and line_no > limit:
                    break
                try:
                    row = json.loads(line)
                except ValueError:
                    failed += 1
                    continue
                file_rel = str(row.get("file") or "")
                path = root / file_rel if file_rel else None
                if path is None or not path.exists():
                    failed += 1
                    continue
                post = _parse_post(path, row)
                if post is None:
                    failed += 1
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM forum_posts WHERE id = ?", (post["id"],)
                ).fetchone()
                if exists:
                    skipped += 1
                    continue
                conn.execute(
                    """
                    INSERT INTO forum_posts(
                        id, source_id, title, topic, created_at, updated_at,
                        votes, comments, relevance, url, file_path, content, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        post["id"],
                        post["source_id"],
                        post["title"],
                        post["topic"],
                        post["created_at"],
                        post["updated_at"],
                        post["votes"],
                        post["comments"],
                        post["relevance"],
                        post["url"],
                        post["file_path"],
                        post["content"],
                        now,
                    ),
                )
                imported += 1
                if imported % 500 == 0:
                    logger.info("Forum import progress: %s posts", imported)
    logger.info(
        "Forum import finished: imported=%s skipped=%s failed=%s",
        imported,
        skipped,
        failed,
    )
    return {"imported": imported, "skipped": skipped, "failed": failed}


def forum_stats(config: Config) -> dict[str, Any]:
    with connection(config) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COUNT(DISTINCT topic) AS topics, "
            "MIN(created_at) AS first_post, MAX(created_at) AS last_post "
            "FROM forum_posts"
        ).fetchone()
    return {
        "posts": int(row["n"] or 0) if row else 0,
        "topics": int(row["topics"] or 0) if row else 0,
        "first_post": row["first_post"] if row else None,
        "last_post": row["last_post"] if row else None,
    }


def _row_to_post(row: Any, snippet_key: str = "snippet") -> dict[str, Any]:
    item = dict(row)
    return {
        "id": item.get("id"),
        "title": item.get("title"),
        "topic": item.get("topic"),
        "date": item.get("created_at"),
        "votes": item.get("votes"),
        "relevance": item.get("relevance"),
        "url": item.get("url"),
        "snippet": item.get(snippet_key) or str(item.get("content") or "")[:800],
        "content": str(item.get("content") or "")[:2000],
        "source": "local_forum",
    }


def promote_forum_posts(
    config: Config,
    query: str,
    limit: int = 3,
) -> list[str]:
    ids: list[str] = []
    for post in search_forum_local(config, query, limit=limit):
        ids.append(
            add_idea(
                config,
                title=str(post.get("title") or "forum post")[:200],
                description=str(post.get("content") or post.get("snippet") or "")[:2000],
                scope="forum",
                scope_id=str(post.get("topic") or "forum"),
                rationale="Promoted from the local BRAIN forum corpus.",
                priority=40,
                evidence={
                    "url": post.get("url"),
                    "votes": post.get("votes"),
                    "date": post.get("date"),
                },
                sources={"forum": [post.get("title")]},
            )
        )
    return ids


def search_forum_local(
    config: Config,
    query: str,
    limit: int = 5,
) -> list[dict[str, Any]]:
    query = str(query or "").strip()
    if not query:
        return []
    terms = _query_terms(query)
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    with connection(config) as conn:
        if terms:
            fts_query = " OR ".join(f'"{term}"' for term in terms[:6])
            try:
                rows = conn.execute(
                    "SELECT p.id, p.title, p.topic, p.created_at, p.votes, "
                    "p.relevance, p.url, substr(p.content, 1, 2000) AS content, "
                    "snippet(forum_posts_fts, 2, '[', ']', '…', 24) AS snippet "
                    "FROM forum_posts_fts f JOIN forum_posts p ON p.rowid = f.rowid "
                    "WHERE forum_posts_fts MATCH ? ORDER BY rank LIMIT ?",
                    (fts_query, max(1, int(limit))),
                ).fetchall()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Forum FTS query failed: %s", exc)
                rows = []
            for row in rows:
                item = _row_to_post(row)
                if item["id"] and item["id"] not in seen:
                    seen.add(item["id"])
                    results.append(item)
        if len(results) < limit:
            like = f"%{query}%"
            try:
                rows = conn.execute(
                    "SELECT id, title, topic, created_at, votes, relevance, url, "
                    "substr(content, 1, 2000) AS content, "
                    "substr(content, 1, 800) AS snippet "
                    "FROM forum_posts "
                    "WHERE title LIKE ? OR content LIKE ? OR topic LIKE ? "
                    "ORDER BY votes DESC, relevance DESC LIMIT ?",
                    (like, like, like, max(1, int(limit))),
                ).fetchall()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Forum LIKE query failed: %s", exc)
                rows = []
            for row in rows:
                item = _row_to_post(row)
                if item["id"] and item["id"] not in seen:
                    seen.add(item["id"])
                    results.append(item)
                if len(results) >= limit:
                    break
    return results[:limit]
