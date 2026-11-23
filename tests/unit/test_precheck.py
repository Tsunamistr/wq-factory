"""Pre-submit screening: only measured metric failures block."""

from __future__ import annotations

from wq_factory.evaluation.precheck import blocking_checks, blocking_reason


def _check(name, result, value=None, limit=None):
    return {"name": name, "result": result, "value": value, "limit": limit}


def test_measured_fail_blocks():
    blocked = blocking_checks([_check("PROD_CORRELATION", "FAIL", 0.8565, 0.7)])
    assert blocked
    assert "PROD_CORRELATION" in blocking_reason(blocked)


def test_error_result_does_not_block():
    assert blocking_checks([_check("PROD_CORRELATION", "ERROR")]) == []


def test_fail_without_value_does_not_block():
    assert blocking_checks([_check("CONCENTRATED_WEIGHT", "FAIL")]) == []


def test_pending_and_pass_do_not_block():
    checks = [
        _check("PROD_CORRELATION", "PENDING"),
        _check("SELF_CORRELATION", "PASS", 0.3, 0.7),
    ]
    assert blocking_checks(checks) == []


def test_exempt_checks_are_skipped():
    blocked = blocking_checks(
        [_check("LOW_FITNESS", "FAIL", 0.5, 1.0)],
        exempt={"LOW_FITNESS"},
    )
    assert blocked == []


def test_strict_structural_check_blocks_even_without_a_value():
    from wq_factory.evaluation.precheck import blocking_checks

    checks = [{"name": "PURE_POWER_POOL_THEME", "result": "FAIL"}]
    # Valueless failures are normally ignored (only measured metrics gate).
    assert blocking_checks(checks) == []
    blocked = blocking_checks(checks, strict_names={"PURE_POWER_POOL_THEME"})
    assert blocked and blocked[0]["name"] == "PURE_POWER_POOL_THEME"
