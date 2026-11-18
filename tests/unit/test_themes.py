

def test_power_pool_shape_enforces_field_and_operator_limits():
    from wq_factory.research.themes import power_pool_shape

    operators = {"rank", "ts_delta", "ts_mean", "group_rank", "group_neutralize", "subtract", "add", "divide"}

    ok, reason = power_pool_shape("group_rank(ts_delta(close, 5), sector)", operators)
    assert ok and reason == ""

    four_fields = "add(add(rank(close), rank(volume)), add(rank(vwap), rank(cap)))"
    ok, reason = power_pool_shape(four_fields, operators)
    assert not ok and "unique fields" in reason

    names = ["op1", "op2", "op3", "op4", "op5", "op6", "op7", "op8", "op9"]
    nested = "close"
    for name in names:
        nested = f"{name}({nested})"
    ok, reason = power_pool_shape(nested, set(names))
    assert not ok and "operators" in reason
