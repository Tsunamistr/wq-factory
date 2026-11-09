"""Tests for paper metadata persistence guards."""

from __future__ import annotations

import json

from wq_factory.research.papers import _authors_json


def test_authors_json_caps_malformed_provider_rows():
    payload = _authors_json(["Ada Lovelace", "Alan Turing", "x" * 100000])
    authors = json.loads(payload)
    assert authors[:2] == ["Ada Lovelace", "Alan Turing"]
    assert len(authors[2]) == 300
    assert len(payload) < 2000


def test_authors_json_handles_string_and_duplicates():
    assert json.loads(_authors_json("Ada Lovelace")) == ["Ada Lovelace"]
    assert json.loads(_authors_json(["Ada", "Ada", ""])) == ["Ada"]
