from wq_factory.expressions.hash import expression_hash, normalize_expression


def test_normalize_expression_collapses_whitespace():
    assert normalize_expression("  ts_zscore( close , 20 )  ") == "ts_zscore( close , 20 )"
    assert normalize_expression("a\n\t+ b") == "a + b"


def test_hash_is_stable_across_whitespace():
    settings = {"region": "USA", "delay": 1, "universe": "TOP3000"}
    assert expression_hash("rank(close)", settings) == expression_hash("  rank(close)  ", settings)


def test_hash_changes_with_settings():
    left = expression_hash("rank(close)", {"region": "USA"})
    right = expression_hash("rank(close)", {"region": "EUR"})
    assert left != right
