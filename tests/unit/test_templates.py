"""Template library coverage for the non-fundamental families."""

from __future__ import annotations

from wq_factory.expressions.lint import lint_expression
from wq_factory.expressions.templates import generate_expressions


def _direction(family: str):
    return {"dataset_family": family, "region": "USA", "delay": 1}


def test_analyst_templates_use_real_analyst_fields():
    expressions = generate_expressions(_direction("analyst"), limit=40)
    assert expressions
    for expression in expressions:
        assert "anl" in expression or "analyst_count" in expression
        assert lint_expression(expression).ok


def test_pv_templates_are_valid_expressions():
    expressions = generate_expressions(_direction("pv"), limit=40)
    assert expressions
    for expression in expressions:
        assert lint_expression(expression).ok


def test_unknown_family_still_returns_nothing():
    assert generate_expressions(_direction("model"), limit=10) == []
