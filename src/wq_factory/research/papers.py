"""Paper discovery and local library ingestion.

Sources:
- arXiv (q-fin / econ / stat.ML)
- OpenAlex (journals, SSRN-like working papers, NBER, etc.)
- Local PDFs ingested from the ``papers/`` directory

The goal is to give the research agents mechanisms that are not already
described in the platform documentation, which is heavily mined by other
consultants.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import zipfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import requests

from ..config import Config
from ..db.connection import connection, row_to_dict, transaction
from ..db.knowledge import add_idea
from ..logging import get_logger
from ..utils.time import utc_now_iso

logger = get_logger("research.papers")

ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV_API = "https://export.arxiv.org/api/query"
OPENALEX_API = "https://api.openalex.org/works"
CROSSREF_API = "https://api.crossref.org/works"
DEFAULT_CATEGORIES = ("q-fin.PM", "q-fin.ST", "q-fin.TR", "q-fin.GN", "econ.EM", "stat.ML")
_WS = re.compile(r"\s+")
_LAST_REQUEST: dict[str, float] = {"arxiv": 0.0, "openalex": 0.0, "crossref": 0.0}


def _throttle(source: str, interval: float) -> None:
    elapsed = time.time() - _LAST_REQUEST.get(source, 0.0)
    if elapsed < interval:
        time.sleep(interval - elapsed)
    _LAST_REQUEST[source] = time.time()


def _clean(value: str) -> str:
    return _WS.sub(" ", str(value or "")).strip()


def _query_terms(query: str, limit: int = 6) -> list[str]:
    text = str(query or "").replace("_", " ").replace("-", " ")
    terms = [term for term in re.findall(r"[A-Za-z]{3,}", text)]
    stop = {
        "the", "and", "for", "with", "from", "into", "using", "based", "alpha", "alphas",
        "data", "dataset", "field", "fields", "signal", "signals",
    }
    result: list[str] = []
    for term in terms:
        lowered = term.lower()
        if lowered in stop or lowered in result:
            continue
        result.append(lowered)
        if len(result) >= limit:
            break
    return result


# --- arXiv -----------------------------------------------------------------


def search_arxiv(query: str, max_results: int = 5, categories: tuple[str, ...] = DEFAULT_CATEGORIES) -> list[dict[str, Any]]:
    terms = _query_terms(query)
    if not terms:
        return []
    category_query = " OR ".join(f"cat:{category}" for category in categories)
    # Try a focused AND query first, then fall back to OR if it is too narrow.
    for joiner in (" AND ", " OR "):
        text_query = joiner.join(f'all:"{term}"' for term in terms[:3 if joiner == " AND " else len(terms)])
        search_query = f"({text_query}) AND ({category_query})"
        _throttle("arxiv", 3.0)
        try:
            response = requests.get(
                ARXIV_API,
                params={
                    "search_query": search_query,
                    "start": 0,
                    "max_results": max_results,
                    "sortBy": "relevance",
                    "sortOrder": "descending",
                },
                headers={"User-Agent": "wq-factory/0.1"},
                timeout=30,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.warning("arXiv search failed: %s", exc)
            return []
        root = ET.fromstring(response.text)
        papers: list[dict[str, Any]] = []
        for entry in root.findall(f"{ATOM}entry"):
            paper_id = (entry.findtext(f"{ATOM}id") or "").strip()
            title = _clean(entry.findtext(f"{ATOM}title") or "")
            summary = _clean(entry.findtext(f"{ATOM}summary") or "")
            published = (entry.findtext(f"{ATOM}published") or "").strip()
            authors = [
                _clean(author.findtext(f"{ATOM}name") or "")
                for author in entry.findall(f"{ATOM}author")
            ]
            if not title:
                continue
            papers.append(
                {
                    "source": "arxiv",
                    "external_id": paper_id.rsplit("/", 1)[-1],
                    "title": title,
                    "abstract": summary,
                    "authors": [author for author in authors if author],
                    "year": int(published[:4]) if published[:4].isdigit() else None,
                    "url": paper_id,
                }
            )
        if papers:
            return papers
    return []


# --- OpenAlex --------------------------------------------------------------


def _openalex_abstract(inverted: dict[str, list[int]] | None) -> str:
    if not inverted:
        return ""
    positions: list[tuple[int, str]] = []
    for word, indexes in inverted.items():
        for index in indexes or []:
            positions.append((index, word))
    return " ".join(word for _, word in sorted(positions))


def search_openalex(query: str, max_results: int = 5) -> list[dict[str, Any]]:
    terms = _query_terms(query)
    if not terms:
        return []
    response = None
    for attempt in range(2):
        _throttle("openalex", 1.0)
        try:
            response = requests.get(
                OPENALEX_API,
                params={
                    "search": " ".join(terms),
                    "per-page": max_results,
                    "sort": "relevance_score:desc",
                    "filter": "from_publication_date:2018-01-01",
                    "mailto": "research@example.com",
                },
                headers={"User-Agent": "wq-factory/0.1 (mailto:research@example.com)"},
                timeout=30,
            )
            if response.status_code == 429:
                time.sleep(2)
                continue
            response.raise_for_status()
            break
        except requests.RequestException as exc:
            logger.warning("OpenAlex search failed: %s", exc)
            return []
    if response is None or response.status_code != 200:
        logger.warning("OpenAlex unavailable; continuing with arXiv/local papers")
        return []
    payload = response.json()
    papers: list[dict[str, Any]] = []
    for item in payload.get("results") or []:
        title = _clean(item.get("title") or "")
        if not title:
            continue
        abstract = _openalex_abstract(item.get("abstract_inverted_index"))
        authors = [
            _clean((authorship.get("author") or {}).get("display_name") or "")
            for authorship in item.get("authorships") or []
        ]
        papers.append(
            {
                "source": "openalex",
                "external_id": str(item.get("id") or "").rsplit("/", 1)[-1],
                "title": title,
                "abstract": abstract,
                "authors": [author for author in authors if author],
                "year": item.get("publication_year"),
                "url": item.get("doi") or item.get("id") or "",
            }
        )
    return papers


# --- CrossRef ---------------------------------------------------------------


def search_crossref(query: str, max_results: int = 5) -> list[dict[str, Any]]:
    terms = _query_terms(query)
    if not terms:
        return []
    _throttle("crossref", 1.0)
    try:
        response = requests.get(
            CROSSREF_API,
            params={
                "query": " ".join(terms),
                "rows": max_results,
                "filter": "from-pub-date:2018-01-01",
                "select": "DOI,title,abstract,author,issued",
            },
            headers={"User-Agent": "wq-factory/0.1 (mailto:research@example.com)"},
            timeout=30,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("CrossRef search failed: %s", exc)
        return []
    papers: list[dict[str, Any]] = []
    for item in (response.json().get("message") or {}).get("items") or []:
        title = _clean(" ".join(item.get("title") or []))
        if not title:
            continue
        abstract = _clean(re.sub(r"<[^>]+>", " ", item.get("abstract") or ""))
        authors = [
            _clean(f"{author.get('given', '')} {author.get('family', '')}")
            for author in item.get("author") or []
        ]
        issued = (item.get("issued") or {}).get("date-parts") or [[None]]
        year = issued[0][0] if issued and issued[0] else None
        doi = item.get("DOI") or ""
        papers.append(
            {
                "source": "crossref",
                "external_id": doi or title,
                "title": title,
                "abstract": abstract,
                "authors": [author for author in authors if author],
                "year": year,
                "url": f"https://doi.org/{doi}" if doi else "",
            }
        )
    return papers


# --- local PDF library -----------------------------------------------------


def papers_dir(config: Config) -> Path:
    configured = config.get("research.papers_dir")
    return Path(str(configured)).expanduser() if configured else config.root / "papers"


SUPPORTED_SUFFIXES = {
    ".pdf",
    ".txt",
    ".md",
    ".markdown",
    ".rst",
    ".html",
    ".htm",
    ".docx",
    ".epub",
    ".rtf",
}


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip = True
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self._skip = False

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


def _html_to_text(html: str) -> str:
    parser = _HTMLText()
    try:
        parser.feed(html)
    except Exception:  # noqa: BLE001
        return html
    return parser.text()


def _pdf_to_text(path: Path) -> str:
    completed = subprocess.run(
        ["pdftotext", "-layout", str(path), "-"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr[-300:])
    return completed.stdout


def _docx_to_text(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("word/document.xml")
    root = ET.fromstring(xml)
    namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paragraphs: list[str] = []
    for paragraph in root.findall(".//w:p", namespace):
        texts = [node.text or "" for node in paragraph.findall(".//w:t", namespace)]
        if texts:
            paragraphs.append("".join(texts))
    return "\n".join(paragraphs)


def _epub_to_text(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        names = [
            name
            for name in archive.namelist()
            if name.lower().endswith((".xhtml", ".html", ".htm"))
        ]
        parts: list[str] = []
        for name in sorted(names):
            try:
                parts.append(
                    _html_to_text(archive.read(name).decode("utf-8", errors="ignore"))
                )
            except Exception:  # noqa: BLE001
                continue
    return "\n".join(parts)


def _rtf_to_text(text: str) -> str:
    text = re.sub(r"\\'[0-9a-fA-F]{2}", " ", text)
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", " ", text)
    return text.replace("{", " ").replace("}", " ")


def ingest_document(config: Config, path: str | Path) -> dict[str, Any] | None:
    source = Path(path).expanduser()
    if not source.exists() or not source.is_file():
        logger.warning("Not a file: %s", source)
        return None
    suffix = source.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        logger.warning("Unsupported file type %s: %s", suffix, source)
        return None
    try:
        if suffix == ".pdf":
            raw = _pdf_to_text(source)
        elif suffix in {".html", ".htm"}:
            raw = _html_to_text(source.read_text(encoding="utf-8", errors="ignore"))
        elif suffix == ".docx":
            raw = _docx_to_text(source)
        elif suffix == ".epub":
            raw = _epub_to_text(source)
        elif suffix == ".rtf":
            raw = _rtf_to_text(source.read_text(encoding="utf-8", errors="ignore"))
        else:
            raw = source.read_text(encoding="utf-8", errors="ignore")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Extraction failed for %s: %s", source, exc)
        return None
    text = _clean(raw)
    if len(text) < 200:
        logger.warning("Extracted text too short: %s", source)
        return None
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    title = lines[0][:200] if lines else source.stem
    paper = {
        "source": "local",
        "external_id": str(source.resolve()),
        "title": title,
        "abstract": text[:1200],
        "authors": [],
        "year": None,
        "url": str(source.resolve()),
        "text": text,
    }
    save_papers(config, [paper])
    return paper


def ingest_pdf(config: Config, path: str | Path) -> dict[str, Any] | None:
    """Backward-compatible alias; PDFs are one of several supported formats."""
    return ingest_document(config, path)


def ingest_directory(
    config: Config,
    directory: str | Path | None = None,
) -> int:
    root = Path(directory).expanduser() if directory else papers_dir(config)
    if not root.exists():
        return 0
    count = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED_SUFFIXES:
            continue
        relative = path.relative_to(root)
        if any(part.startswith("forum_") for part in relative.parts):
            # The forum corpus is imported into forum_posts, not papers.
            continue
        if ingest_document(config, path):
            count += 1
    return count


def search_library(config: Config, query: str, limit: int = 5, strict: bool = False) -> list[dict[str, Any]]:
    terms = _query_terms(query)
    if not terms:
        return []
    rows: list[Any] = []
    joins = ((" AND ", terms[:3]),) if strict else ((" AND ", terms[:3]), (" OR ", terms))
    with connection(config) as conn:
        for joiner, selected in joins:
            where = f" {joiner} ".join(
                "(title LIKE ? OR abstract LIKE ? OR text LIKE ?)" for _ in selected
            )
            params: list[Any] = []
            for term in selected:
                like = f"%{term}%"
                params.extend([like, like, like])
            params.append(limit)
            rows = conn.execute(
                f"SELECT * FROM papers WHERE ({where}) ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            if rows:
                break
    results = []
    for row in rows:
        item = row_to_dict(row) or {}
        text = str(item.get("text") or item.get("abstract") or "")
        snippet = text[:400]
        for term in terms:
            index = text.lower().find(term)
            if index >= 0:
                snippet = text[max(0, index - 120) : index + 320]
                break
        item["abstract"] = _clean(snippet)
        item.pop("text", None)
        results.append(item)
    return results


# --- persistence and combined search --------------------------------------


def _authors_json(value: Any) -> str:
    """Cap author metadata so a malformed provider row cannot bloat the DB."""
    if isinstance(value, str):
        value = [value]
    authors: list[str] = []
    for item in value or []:
        text = str(item or "").strip()[:300]
        if text and text not in authors:
            authors.append(text)
        if len(authors) >= 50:
            break
    return json.dumps(authors, ensure_ascii=False)


def save_papers(config: Config, papers: list[dict[str, Any]]) -> list[str]:
    saved: list[str] = []
    now = utc_now_iso()
    with transaction(config) as conn:
        for paper in papers:
            external_id = str(paper.get("external_id") or paper.get("url") or "")
            paper_id = f"{paper.get('source', 'paper')}:{external_id}"[:200]
            if not external_id:
                continue
            conn.execute(
                """
                INSERT INTO papers(id, source, external_id, title, abstract, authors, year, url, text, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    abstract = excluded.abstract,
                    authors = excluded.authors,
                    year = excluded.year,
                    url = excluded.url,
                    text = COALESCE(excluded.text, papers.text)
                """,
                (
                    paper_id,
                    paper.get("source"),
                    external_id,
                    paper.get("title") or "",
                    paper.get("abstract") or "",
                    _authors_json(paper.get("authors")),
                    paper.get("year"),
                    paper.get("url") or "",
                    paper.get("text"),
                    now,
                ),
            )
            saved.append(paper_id)
    return saved


def search_local_papers(
    config: Config,
    query: str,
    max_results: int = 5,
) -> list[dict[str, Any]]:
    """Search only papers already stored locally. Never touches the network."""
    combined: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(paper: dict[str, Any]) -> bool:
        key = _clean(paper.get("title") or "").lower()[:90]
        if not key or key in seen:
            return False
        seen.add(key)
        combined.append(paper)
        return len(combined) >= max_results

    for paper in search_library(config, query, max_results, strict=True):
        if add(paper):
            return combined
    for paper in search_library(config, query, max_results, strict=False):
        if add(paper):
            break
    return combined


def search_papers(config: Config, query: str, max_results: int = 5) -> list[dict[str, Any]]:
    """Search the local paper cache first, then arXiv and OpenAlex."""
    combined: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(paper: dict[str, Any]) -> bool:
        key = _clean(paper.get("title") or "").lower()[:90]
        if not key or key in seen:
            return False
        seen.add(key)
        combined.append(paper)
        return len(combined) >= max_results

    for paper in search_library(config, query, max_results, strict=True):
        if add(paper):
            return combined

    with ThreadPoolExecutor(max_workers=3) as pool:
        arxiv_future = pool.submit(search_arxiv, query, max_results)
        openalex_future = pool.submit(search_openalex, query, max_results)
        crossref_future = pool.submit(search_crossref, query, max_results)
        groups = [arxiv_future.result(), openalex_future.result(), crossref_future.result()]

    for group in groups:
        for paper in group:
            if add(paper):
                break
        if len(combined) >= max_results:
            break

    if combined:
        try:
            save_papers(config, combined)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not persist papers: %s", exc)
    return combined


GENERIC_TERMS = {
    "prediction", "predict", "return", "returns", "stock", "stocks", "price", "prices",
    "market", "markets", "learning", "deep", "neural", "network", "model", "models",
    "time", "series", "factor", "factors", "alpha", "alphas",
}


def _paper_score(paper: dict[str, Any], terms: list[str]) -> int:
    title = str(paper.get("title") or "").lower()
    abstract = str(paper.get("abstract") or "").lower()
    score = 0
    specific_title = False
    for term in terms:
        if term in title:
            score += 2
            if term not in GENERIC_TERMS:
                specific_title = True
        elif term in abstract:
            score += 1
    if not specific_title:
        return 0
    year = int(paper.get("year") or 0)
    if year >= 2024:
        score += 2
    elif year >= 2020:
        score += 1
    if len(abstract) >= 300:
        score += 1
    return score


def promote_papers_to_ideas(
    config: Config,
    papers: list[dict[str, Any]],
    *,
    dataset_id: str,
    region: str = "USA",
    delay: int = 1,
    universe: str = "TOP3000",
    limit: int = 3,
    min_score: int = 3,
    query: str | None = None,
) -> list[str]:
    """Turn the most relevant papers into tracked ideas for the Hypothesis agent."""
    terms = _query_terms(f"{dataset_id} {region} {query or ''}")
    core_terms = [term for term in _query_terms(dataset_id) if term not in GENERIC_TERMS]
    with connection(config) as conn:
        existing = {
            str(row["title"]).lower()
            for row in conn.execute("SELECT title FROM ideas WHERE scope = 'paper'").fetchall()
        }
    ranked = sorted(papers, key=lambda paper: _paper_score(paper, terms), reverse=True)
    saved: list[str] = []
    for paper in ranked:
        title = str(paper.get("title") or "").strip()
        if not title or title.lower() in existing:
            continue
        if core_terms and not any(term in title.lower() for term in core_terms):
            continue
        if _paper_score(paper, terms) < min_score:
            continue
        idea_id = add_idea(
            config,
            title=title[:200],
            description=str(paper.get("abstract") or "")[:2000],
            scope="paper",
            scope_id=dataset_id,
            rationale=(
                f"Paper-driven idea from {paper.get('source')} "
                f"({paper.get('year') or 'n/a'}); use the mechanism, not the formula."
            ),
            priority=25,
            evidence={
                "url": paper.get("url"),
                "source": paper.get("source"),
                "year": paper.get("year"),
            },
            sources={
                "dataset_id": dataset_id,
                "region": region,
                "delay": delay,
                "universe": universe,
                "papers": [title],
                "docs": [],
                "forum": [],
            },
        )
        existing.add(title.lower())
        saved.append(idea_id)
        if len(saved) >= limit:
            break
    return saved


def list_papers(config: Config, limit: int = 50, source: str | None = None) -> list[dict[str, Any]]:
    query = "SELECT id, source, external_id, title, authors, year, url, substr(abstract, 1, 400) AS abstract, created_at FROM papers"
    params: list[Any] = []
    if source:
        query += " WHERE source = ?"
        params.append(source)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    with connection(config) as conn:
        rows = conn.execute(query, params).fetchall()
        return [row_to_dict(row) for row in rows]
