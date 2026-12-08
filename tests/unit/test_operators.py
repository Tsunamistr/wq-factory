"""Tests for the local-first operator catalog."""

from __future__ import annotations

from wq_factory.platform.cache import write_cache
from wq_factory.platform.client import PlatformClient
from wq_factory.research.operators import local_operator_catalog


def test_local_operator_catalog_reads_platform_cache_format(config):
    write_cache(
        config.data_dir / "cache",
        "operators.json",
        [{"name": "rank", "definition": "rank(x)"}],
    )
    rows = local_operator_catalog(config)
    assert rows == [{"name": "rank", "definition": "rank(x)"}]


def test_get_operators_uses_local_file_without_network(config, monkeypatch):
    write_cache(
        config.data_dir / "cache",
        "operators.json",
        [{"name": "rank", "definition": "rank(x)"}],
    )
    config.credentials_path.write_text(
        '{"email": "test@example.com", "password": "not-a-real-credential"}',
        encoding="utf-8",
    )
    client = PlatformClient.from_config(config)
    monkeypatch.setattr(
        client,
        "ensure_authenticated",
        lambda: (_ for _ in ()).throw(AssertionError("platform request not expected")),
    )
    assert client.get_operators() == [{"name": "rank", "definition": "rank(x)"}]
