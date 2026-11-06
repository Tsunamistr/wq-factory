"""Forum idea search via the cnhkmcp venv."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from ..config import Config
from ..logging import get_logger

logger = get_logger("research.forum")

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "forum_search.py"

# The forum sits behind Cloudflare and frequently returns 403/429. Once it
# fails, stop paying the ~30s subprocess cost on every research cycle.
_blocked_until: float = 0.0
_BLOCK_SECONDS = 1800.0


def _block(reason: str) -> None:
    global _blocked_until
    _blocked_until = time.time() + _BLOCK_SECONDS
    logger.warning("Forum disabled for %ss: %s", int(_BLOCK_SECONDS), reason)


def search_forum(config: Config, query: str, max_results: int = 8) -> list[dict[str, Any]]:
    if time.time() < _blocked_until:
        return []
    python = str(
        config.get(
            "research.cnhkmcp_python",
            "/home/ubuntu/.local/share/cnhkmcp/venv/bin/python",
        )
    )
    env = os.environ.copy()
    proxy = str(config.get("research.papers_proxy") or "").strip()
    if proxy:
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy
        env["ALL_PROXY"] = proxy
    try:
        completed = subprocess.run(
            [python, str(SCRIPT), query, str(max_results)],
            capture_output=True,
            text=True,
            timeout=90,
            env=env,
        )
    except Exception as exc:  # noqa: BLE001
        _block(str(exc))
        return []
    try:
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        _block(f"non-JSON output: {completed.stderr[-300:]}")
        return []
    if isinstance(payload, dict) and payload.get("error"):
        _block(str(payload["error"]))
        return []
    rows = payload.get("results") or payload.get("posts") or []
    posts = []
    for row in rows[:max_results]:
        if not isinstance(row, dict):
            continue
        posts.append(
            {
                "id": row.get("id"),
                "title": row.get("title") or row.get("name"),
                "url": row.get("html_url") or row.get("url"),
                "snippet": (row.get("snippet") or row.get("body") or "")[:500],
                "votes": row.get("vote_sum"),
            }
        )
    return posts
