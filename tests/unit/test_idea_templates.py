"""Tests for platform dataset listing and idea-to-template compilation."""

from __future__ import annotations

from wq_factory.db.connection import connection
from wq_factory.research import datasets as dataset_module
from wq_factory.research import idea_service
from wq_factory.research.generators import BASIC_OPS, TS_OPS
from wq_factory.research.idea_templates import (
    normalise_spec,
    render_template,
    template_placeholders,
)

KNOWN_OPERATORS = set(BASIC_OPS) | set(TS_OPS) | {
    "group_cartesian_product",
    "group_max",
    "group_mean",
    "group_min",
    "group_neutralize",
    "group_normalize",
    "group_rank",
    "group_scale",
    "group_zscore",
    "rank",
    "subtract",
    "trade_when",
    "ts_backfill",
    "ts_corr",
    "ts_covariance",
    "ts_regression",
    "ts_step",
    "vector_neut",
}


def test_list_platform_datasets_normalises_and_filters(monkeypatch):
    class FakeClient:
        def get_datasets(self, **kwargs):
            return {
                "results": [
                    {
                        "id": "analyst4",
                        "name": "Analyst Estimates",
                        "category": {"id": "analyst", "name": "Analyst"},
                        "subcategory": {"id": "analyst", "name": "Estimates"},
                        "description": "consensus and revision data",
                        "fieldCount": 120,
                        "alphaCount": 80,
                        "userCount": 20,
                        "coverage": 0.9,
                        "dateCoverage": 0.95,
                        "pyramidMultiplier": 1.8,
                    },
                    {
                        "id": "news1",
                        "name": "News Sentiment",
                        "category": {"id": "news", "name": "News"},
                        "subcategory": {"id": "news", "name": "Sentiment"},
                        "description": "news text",
                        "fieldCount": 10,
                        "alphaCount": 900,
                        "userCount": 300,
                        "coverage": 0.6,
                        "dateCoverage": 0.7,
                        "pyramidMultiplier": 1.0,
                    },
                ]
            }

    monkeypatch.setattr(
        dataset_module.PlatformClient,
        "from_config",
        classmethod(lambda cls, config: FakeClient()),
    )
    rows = dataset_module.list_platform_datasets(
        object(), region="EUR", delay=1, universe="TOP2500", search="analyst", limit=10
    )
    assert len(rows) == 1
    assert rows[0]["dataset_id"] == "analyst4"
    assert rows[0]["field_count"] == 120
    assert rows[0]["region"] == "EUR"


def test_template_placeholders():
    assert template_placeholders(
        "group_rank(ts_zscore({field}, {window}), {group})"
    ) == ["field", "window", "group"]


def test_normalise_spec_fills_field_pool():
    spec = normalise_spec(
        {
            "name": "revision",
            "template": "group_rank(ts_zscore({field}, {window}), {group})",
            "variables": {"window": [20, 60], "group": ["industry", "sector"]},
            "priority": 40,
        },
        fields=[{"id": "f1"}, {"id": "f2"}, {"id": "f3"}],
    )
    assert spec is not None
    assert spec["variables"]["field"] == ["f1", "f2", "f3"]
    assert spec["product_size"] == 12


def test_normalise_spec_rejects_semicolon_and_missing_field():
    assert (
        normalise_spec(
            {"template": "x = {field};", "variables": {}},
            fields=[{"id": "f1"}],
        )
        is None
    )
    assert (
        normalise_spec(
            {"template": "rank(close)", "variables": {}},
            fields=[{"id": "f1"}],
        )
        is None
    )


def test_render_template_is_deterministic():
    variables = {"field": ["f1", "f2"], "window": [20, 60], "group": ["industry"]}
    template = "group_rank(ts_zscore({field}, {window}), {group})"
    first = render_template(template, variables, limit=4, seed=7)
    second = render_template(template, variables, limit=4, seed=7)
    assert [item["expression"] for item in first] == [
        item["expression"] for item in second
    ]
    assert len(first) == 4
    assert all("{field}" not in item["expression"] for item in first)


def _fake_inputs(config, **kwargs):
    return {
        "fields": [
            {"id": "f1", "score": 1.0, "type": "MATRIX"},
            {"id": "f2", "score": 0.9, "type": "MATRIX"},
        ],
        "focus_fields": [],
        "known_operators": KNOWN_OPERATORS,
        "operator_specs": {},
        "history": [],
        "feedback": {"failure_counts": {}, "suggestions": []},
        "direction": {"id": "D-TEST", "thesis": "test"},
        "settings": {
            "region": "USA",
            "delay": 1,
            "universe": "TOP3000",
            "neutralization": "NONE",
            "decay": 0,
            "truncation": 0.08,
        },
        "neutralization": "NONE",
    }


def test_generate_from_idea_writes_idea_template(config, monkeypatch):
    monkeypatch.setattr(idea_service, "build_generation_inputs", _fake_inputs)
    monkeypatch.setattr(idea_service, "llm_allowed", lambda cfg: True)
    monkeypatch.setattr(
        idea_service,
        "template_specs_from_idea",
        lambda *args, **kwargs: [
            {
                "name": "revision",
                "mechanism": "analyst revision",
                "template": "group_rank(ts_zscore(ts_backfill({field}, {backfill}), {window}), {group})",
                "variables": {
                    "field": ["f1", "f2"],
                    "backfill": [60],
                    "window": [20, 60],
                    "group": ["industry"],
                },
                "priority": 45,
                "product_size": 4,
            }
        ],
    )
    result = idea_service.generate_from_idea(
        config,
        idea="analyst revisions predict returns",
        dataset_ids=["ds"],
        limit=4,
    )
    assert result["generated"] > 0
    assert result["added"] > 0
    with connection(config) as conn:
        rows = conn.execute(
            "SELECT source, dataset_id, hypothesis FROM expression_candidates"
        ).fetchall()
    assert rows
    assert all(row["source"] == "idea_template" for row in rows)
    assert all(row["dataset_id"] == "ds" for row in rows)
    assert all("analyst revisions" in row["hypothesis"] for row in rows)

    second = idea_service.generate_from_idea(
        config,
        idea="analyst revisions predict returns",
        dataset_ids=["ds"],
        limit=4,
    )
    assert second["added"] == 0


def test_generate_from_idea_falls_back_without_llm(config, monkeypatch):
    monkeypatch.setattr(idea_service, "build_generation_inputs", _fake_inputs)
    result = idea_service.generate_from_idea(
        config,
        idea="analyst revisions predict returns",
        dataset_ids=["ds"],
        limit=3,
        no_llm=True,
        dry_run=True,
    )
    assert result["generated"] > 0
    assert result["added"] == 0
    assert result["datasets"][0]["source"] == "idea_fallback"


def test_bulk_idea_generation_prunes_to_target(config, monkeypatch):
    monkeypatch.setattr(idea_service, "llm_allowed", lambda cfg: True)
    fields = [
        {"id": f"f{index}", "score": 1.0 - index * 0.01, "type": "MATRIX"}
        for index in range(40)
    ]

    def bulk_inputs(config, **kwargs):
        data = _fake_inputs(config)
        data["fields"] = fields
        return data

    monkeypatch.setattr(idea_service, "build_generation_inputs", bulk_inputs)
    monkeypatch.setattr(
        idea_service,
        "template_specs_from_idea",
        lambda *args, **kwargs: [
            {
                "name": "revision",
                "mechanism": "analyst revision",
                "template": "group_rank(ts_zscore(ts_backfill({field}, {backfill}), {window}), {group})",
                "variables": {
                    "field": [field["id"] for field in fields],
                    "backfill": ["60"],
                    "window": ["20", "60", "120", "240"],
                    "group": ["industry", "sector", "subindustry"],
                },
                "priority": 45,
                "product_size": 480,
            }
        ],
    )
    result = idea_service.generate_from_idea(
        config,
        idea="analyst revisions predict returns",
        dataset_ids=["ds"],
        limit=250,
        dry_run=True,
    )
    assert result["generated"] == 250
    assert result["datasets"][0]["generated"] == 250
    assert len({item["expression"] for item in result["items"]}) == min(
        250, len(result["items"])
    )
