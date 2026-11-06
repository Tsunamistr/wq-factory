"""Research source ingestion."""

from .arxiv import save_papers_as_ideas, search_arxiv
from .docs import get_document, search_documents

__all__ = ["get_document", "save_papers_as_ideas", "search_arxiv", "search_documents"]
