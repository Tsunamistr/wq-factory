from wq_factory.expressions.lint import lint_expression


def test_valid_expression():
    assert lint_expression("ts_zscore(close, 20)").ok


def test_empty_expression():
    result = lint_expression("")
    assert not result.ok
    assert "empty" in result.errors[0].lower()


def test_unbalanced_parentheses():
    result = lint_expression("ts_zscore(close, 20")
    assert not result.ok


def test_placeholder_rejected():
    result = lint_expression("your_alpha + 1")
    assert not result.ok


def test_semicolon_rejected():
    result = lint_expression("rank(close); rank(open)")
    assert not result.ok
