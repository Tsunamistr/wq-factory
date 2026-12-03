import json
import os

from wq_factory.spc import client, prompts
from wq_factory.spc.prompts import build_prompt, build_sample_output


def test_curated_isins_are_valid():
    assert prompts.CURATED_INSTRUMENTS
    for item in prompts.CURATED_INSTRUMENTS:
        assert client.isin_ok(item["isin"]), item


def test_build_sample_output_is_valid():
    raw = build_sample_output(limit=4)
    payload = json.loads(raw)
    assert len(payload) == 4
    assert client.validate_sample_output(raw) == []


def test_validate_sample_output_rejects_bad_isin():
    payload = json.loads(build_sample_output(limit=1))
    payload[0]["isin"] = "US0378331006"
    errors = client.validate_sample_output(payload)
    assert any("ISIN" in error for error in errors)


def test_validate_sample_output_rejects_negative_return():
    payload = json.loads(build_sample_output(limit=1))
    payload[0]["return_prediction"] = -0.02
    errors = client.validate_sample_output(payload)
    assert any("return_prediction" in error for error in errors)


def test_validate_sample_output_rejects_bad_horizon():
    payload = json.loads(build_sample_output(limit=1))
    payload[0]["investment_horizon"] = 0
    errors = client.validate_sample_output(payload)
    assert any("investment_horizon" in error for error in errors)


def test_build_prompt_contains_required_sections():
    text = build_prompt(task="Rank large caps by revision momentum.")
    for marker in (
        "# TASK",
        "# OUTPUT FORMAT",
        "# STABILITY",
        "confidence_score",
        "investment_horizon",
        "return_prediction",
    ):
        assert marker in text
    assert len(text) < 10000


def test_prompt_matches_required_output_schema():
    assert "company_name" in prompts.REQUIRED_OUTPUT_SCHEMA
    assert "return_prediction" in prompts.REQUIRED_OUTPUT_SCHEMA
