"""Index and search platform documentation bundled with cnhkmcp."""

from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Any

from ..config import Config

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def _clean(value: str) -> str:
    text = html.unescape(_TAG.sub(" ", str(value or "")))
    return _WS.sub(" ", text).strip()


def knowledge_dir(config: Config) -> Path:
    configured = config.get("research.knowledge_dir")
    if configured:
        return Path(str(configured)).expanduser()
    return Path(
        "/home/ubuntu/.local/share/cnhkmcp/venv/lib/python3.12/site-packages/cnhkmcp/knowledge"
    )


def _doc_from_mapping(data: dict[str, Any], path: Path) -> dict[str, Any]:
    title = str(data.get("title") or data.get("name") or path.stem)
    parts: list[str] = []
    for key in ("definition", "description", "documentation", "detail"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(_clean(value))
    for block in data.get("content") or []:
        value = block.get("value") if isinstance(block, dict) else None
        if isinstance(value, dict):
            value = value.get("content")
        if isinstance(value, str):
            cleaned = _clean(value)
            if cleaned:
                parts.append(cleaned)
    text = "\n".join(parts)
    return {
        "id": str(data.get("id") or data.get("name") or path.stem),
        "title": title,
        "text": text,
        "path": str(path),
        "last_modified": data.get("lastModified"),
    }


def _load_documents(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        return [_doc_from_mapping(data, path)]
    if isinstance(data, list):
        documents = []
        for index, item in enumerate(data):
            if isinstance(item, dict):
                document = _doc_from_mapping(item, path)
                if not document["text"]:
                    continue
                document["id"] = f"{path.stem}:{document['id']}:{index}"
                documents.append(document)
        return documents
    return []


def load_documents(config: Config) -> list[dict[str, Any]]:
    directory = knowledge_dir(config)
    if not directory.exists():
        return []
    documents = []
    for path in sorted(directory.glob("*.json")):
        documents.extend(_load_documents(path))
    return documents


def search_documents(config: Config, query: str, limit: int = 10) -> list[dict[str, Any]]:
    terms = [term.lower() for term in re.split(r"\s+", query.strip()) if term]
    if not terms:
        return []
    results = []
    for document in load_documents(config):
        haystack = (document["title"] + "\n" + document["text"]).lower()
        score = sum(haystack.count(term) for term in terms)
        if score == 0:
            continue
        # Find a short snippet around the first matching term.
        index = min((haystack.find(term) for term in terms if haystack.find(term) >= 0), default=0)
        start = max(0, index - 160)
        snippet = document["text"][start : start + 500]
        results.append(
            {
                "id": document["id"],
                "title": document["title"],
                "score": score,
                "snippet": snippet,
                "path": document["path"],
            }
        )
    results.sort(key=lambda item: item["score"], reverse=True)
    return results[:limit]


def get_document(config: Config, document_id: str) -> dict[str, Any] | None:
    for document in load_documents(config):
        if document["id"] == document_id or Path(document["path"]).stem == document_id:
            return document
    return None
