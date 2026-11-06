from wq_factory.expressions.arity import build_specs, parse_definition, validate_arity


def _specs():
    return build_specs(
        [
            {"name": "ts_zscore", "definition": "ts_zscore(x, d)"},
            {"name": "rank", "definition": "rank(x, rate=2)"},
            {"name": "subtract", "definition": "subtract(x, y, filter=false), x - y"},
            {"name": "reverse", "definition": "reverse(x)"},
            {"name": "add", "definition": "add(x, y, filter = false)", "description": "Adds two or more inputs"},
        ]
    )


def test_parse_definition_required_optional():
    spec = parse_definition("ts_zscore(x, d)")
    assert spec is not None
    assert spec.min_args == 2
    assert spec.max_args == 2
    rank = parse_definition("rank(x, rate=2)")
    assert rank.min_args == 1
    assert rank.max_args == 2


def test_arity_valid_and_invalid():
    specs = _specs()
    assert validate_arity("ts_zscore(close, 20)", specs) == []
    assert validate_arity("ts_zscore(close)", specs)
    assert validate_arity("reverse(close, open)", specs)
    assert validate_arity("subtract(a, b, c)", specs) == []
    assert validate_arity("add(a, b, c, d)", specs) == []


def test_nested_calls_are_checked():
    specs = _specs()
    errors = validate_arity("rank(ts_zscore(close))", specs)
    assert any("ts_zscore" in error for error in errors)
