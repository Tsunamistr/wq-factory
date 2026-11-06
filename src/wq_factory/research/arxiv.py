"""arXiv search and paper-to-idea ingestion."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

import requests

from ..config import Config
from ..db.knowledge import add_idea

ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV_API = "http://export.arxiv.org/api/query"


def search_arxiv(query: str, max_results: int = 10, category: str = "q-fin.*") -> list[dict[str, Any]]:
    search_query = f'all:"{query}"'
    if category:
        search_query += f" AND cat:{category}"
    response = requests.get(
        ARXIV_API,
        params={
            "search_query": search_query,
            "start": 0,
            "max_results": max_results,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        },
        timeout=30,
    )
    response.raise_for_status()
    root = ET.fromstring(response.text)
    papers = []
    for entry in root.findall(f"{ATOM}entry"):
        paper_id = (entry.findtext(f"{ATOM}id") or "").strip()
        title = " ".join((entry.findtext(f"{ATOM}title") or "").split())
        summary = " ".join((entry.findtext(f"{ATOM}summary") or "").split())
        published = (entry.findtext(f"{ATOM}published") or "").strip()
        authors = [
            (author.findtext(f"{ATOM}name") or "").strip()
            for author in entry.findall(f"{ATOM}author")
        ]
        papers.append(
            {
                "id": paper_id.rsplit("/", 1)[-1],
                "title": title,
                "summary": summary,
                "authors": [author for author in authors if author],
                "published": published,
                "url": paper_id,
            }
        )
    return papers


def save_papers_as_ideas(config: Config, papers: list[dict[str, Any]], priority: int = 50) -> list[str]:
    idea_ids = []
    for paper in papers:
        idea_id = add_idea(
            config,
            title=paper["title"][:200],
            description=paper["summary"][:2000],
            scope="paper",
            scope_id=paper.get("id"),
            rationale=f"arXiv paper by {', '.join(paper.get('authors') or [])}",
            priority=priority,
            evidence={"url": paper.get("url"), "published": paper.get("published")},
        )
        idea_ids.append(idea_id)
    return idea_ids
