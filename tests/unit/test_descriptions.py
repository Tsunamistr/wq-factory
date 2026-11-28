"""Description template should not expose pipeline audit strings."""

from __future__ import annotations

from wq_factory.policies.pools import description_template

OPERATORS = {"rank", "group_rank", "ts_zscore", "ts_delta"}
FIELDS = {
    "close": "closing price",
    "imb5_score": "SHIELD-OIL resilience score",
}
DEFINITIONS = {
    "rank": "Ranks the input across instruments.",
    "group_rank": "Ranks the input within a group.",
    "ts_zscore": "Z-score of a time series.",
    "ts_delta": "Change over a window.",
}


def _build(expression: str, hypothesis: str) -> str:
    return description_template(
        expression=expression,
        hypothesis=hypothesis,
        operator_names=OPERATORS,
        field_descriptions=FIELDS,
        operator_definitions=DEFINITIONS,
        force=True,
    )


def test_signflip_hypothesis_is_not_exposed():
    text = _build(
        "-(rank(close))",
        "signflip A-20261127-fba24542: negate a -2.15 Sharpe signal; "
        "original failures: IS prefilter: LOW_SHARPE",
    )
    assert "signflip" not in text.lower()
    assert "A-2026" not in text
    assert "reverse side" in text
    assert "Idea:" in text
    assert "Rationale for data used:" in text
    assert "Rationale for operators used:" in text


def test_champion_hypothesis_is_not_exposed():
    text = _build(
        "1 - (group_rank(ts_zscore(close, 252), country))",
        "champion A-20261126-1511a6eb (tier A): neutralization -> SUBINDUSTRY; "
        "parent sharpe=2.99",
    )
    assert "champion" not in text.lower()
    assert "A-2026" not in text
    assert "reverse side" in text
