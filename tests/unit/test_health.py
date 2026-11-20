"""Health facts, doctor actions and read-only DB tool."""

from __future__ import annotations

from wq_factory.agents.tools import _query_db
from wq_factory.db.alphas import create_alpha, set_alpha_status
from wq_factory.db.connection import transaction
from wq_factory.health import apply_doctor_actions, collect_facts, determine_issues


def _simulated_alpha(config, expression: str = "rank(close)") -> str:
    alpha = create_alpha(
        config,
        expression,
        {
            "region": "USA",
            "universe": "TOP3000",
            "delay": 1,
            "neutralization": "INDUSTRY",
            "language": "FASTEXPR",
        },
        status="SIMULATED",
    )
    set_alpha_status(config, alpha["id"], "SIMULATED")
    return alpha["id"]


def _park(config, alpha_id: str) -> None:
    with transaction(config) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO local_checks("
            "alpha_id, passed, reason, sc_value, pp_value, pnl_spike, checked_at"
            ") VALUES (?, 0, 'spike PnL', 0.1, 0.1, 1, '2026-11-20T00:00:00+00:00')",
            (alpha_id,),
        )


def test_parked_alphas_do_not_trigger_check_starved(config):
    alpha_id = _simulated_alpha(config)
    _park(config, alpha_id)

    facts = collect_facts(config)
    assert facts["simulated_without_eval"] == 0
    assert facts["local_gate"]["parked"] == 1

    codes = {issue["code"] for issue in determine_issues(facts)}
    assert "check_starved" not in codes


def test_unparked_alpha_counts_as_pending_check(config):
    _simulated_alpha(config)
    facts = collect_facts(config)
    assert facts["simulated_without_eval"] == 1


def test_doctor_actions_are_off_by_default(config):
    result = {"actions": [{"name": "pause", "reason": "test"}]}
    assert apply_doctor_actions(config, result, {}) == []
    assert not (config.data_dir / "PAUSED").exists()


def test_doctor_actions_whitelist(config):
    config.data.setdefault("health", {})["doctor_actions_enabled"] = True
    result = {
        "actions": [
            {"name": "pause", "reason": "stalled"},
            {"name": "shell_rm_rf", "reason": "not allowed"},
        ]
    }
    applied = apply_doctor_actions(config, result, {})
    assert applied == ["paused scheduler"]
    assert (config.data_dir / "PAUSED").exists()

    applied = apply_doctor_actions(config, {"actions": [{"name": "resume"}]}, {})
    assert applied == ["resumed scheduler"]
    assert not (config.data_dir / "PAUSED").exists()


def test_query_db_is_select_only(config):
    _simulated_alpha(config)
    result = _query_db(config, "SELECT COUNT(*) AS n FROM alphas")
    assert result["count"] == 1
    assert result["rows"][0]["n"] == 1

    for sql in (
        "DELETE FROM alphas",
        "SELECT 1; DELETE FROM alphas",
        "PRAGMA journal_mode",
    ):
        try:
            _query_db(config, sql)
        except ValueError:
            continue
        raise AssertionError(f"query should be rejected: {sql}")
