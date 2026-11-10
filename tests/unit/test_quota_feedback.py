"""Tests for quota feedback holds and generator/template yield."""

from __future__ import annotations

from wq_factory.db.candidates import add_candidates
from wq_factory.db.connection import connection
from wq_factory.policies import quota_feedback, runtime_control
from wq_factory.research import generator_feedback
from wq_factory.research.idea_keywords import extract_search_keywords
from wq_factory.utils.time import utc_now_iso


def _budget(limit: int, used: int, remaining: int) -> dict:
    return {
        "limit": limit,
        "used": used,
        "remaining": remaining,
        "effective_remaining": remaining,
        "platform_limit": limit,
        "platform_remaining": remaining,
        "exploration_used": 0,
    }


def _cycle(key: str = "2026-11-09T13:00") -> dict:
    return {
        "cycle_key": key,
        "cycle_start": "2026-11-08T13:00:00+00:00",
        "cycle_end": "2026-11-09T13:00:00+00:00",
        "seconds_to_reset": 3600,
        "cutoff_at": "2026-11-09T07:00:00+00:00",
    }


def test_quota_hold_created_and_released(config, monkeypatch):
    monkeypatch.setattr(quota_feedback, "quota", type("Q", (), {"status": staticmethod(lambda cfg: _cycle())}))
    monkeypatch.setattr(
        quota_feedback,
        "latest_quota",
        lambda cfg: {"remaining": 10, "limit_value": 5000},
    )
    monkeypatch.setattr(
        quota_feedback.budget,
        "status",
        lambda cfg: _budget(5000, 4990, 10),
    )
    state = quota_feedback.sync(config)
    assert state["hold"] is True
    assert state["recommendation"] == "hold"
    assert quota_feedback.hold_active(config)

    # Quota recovers above the resume floor -> hold released.
    monkeypatch.setattr(
        quota_feedback, "latest_quota", lambda cfg: {"remaining": 500, "limit_value": 5000}
    )
    monkeypatch.setattr(
        quota_feedback.budget,
        "status",
        lambda cfg: _budget(5000, 4500, 500),
    )
    state = quota_feedback.sync(config)
    assert state["hold"] is False
    assert not quota_feedback.hold_active(config)


def test_quota_hold_released_after_cycle_reset(config, monkeypatch):
    monkeypatch.setattr(quota_feedback, "quota", type("Q", (), {"status": staticmethod(lambda cfg: _cycle("C1"))}))
    monkeypatch.setattr(
        quota_feedback, "latest_quota", lambda cfg: {"remaining": 5, "limit_value": 5000}
    )
    monkeypatch.setattr(
        quota_feedback.budget, "status", lambda cfg: _budget(5000, 4995, 5)
    )
    quota_feedback.sync(config)
    assert quota_feedback.hold_active(config)

    monkeypatch.setattr(quota_feedback, "quota", type("Q", (), {"status": staticmethod(lambda cfg: _cycle("C2"))}))
    monkeypatch.setattr(
        quota_feedback, "latest_quota", lambda cfg: {"remaining": 0, "limit_value": 5000}
    )
    state = quota_feedback.sync(config)
    assert state["hold"] is False


def test_generator_feedback_groups_patterns(config):
    added = add_candidates(
        config,
        [
            {
                "expression": "ts_zscore(field_a, 20)",
                "settings": {"region": "USA", "delay": 1, "universe": "TOP3000"},
                "hypothesis": "generator=idea_template; pattern=revision; dataset=ds",
            }
        ],
        source="idea_template",
        dataset_id="ds",
    )
    assert added == 1
    with connection(config) as conn:
        candidate = conn.execute(
            "SELECT id FROM expression_candidates LIMIT 1"
        ).fetchone()
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO alphas(
                id, expression, expression_norm, expression_hash, settings_json,
                status, tier, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "A1",
                "ts_zscore(field_a, 20)",
                "ts_zscore(field_a, 20)",
                "hash-a1",
                "{}",
                "EVALUATED",
                "A",
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO evaluations(
                id, alpha_id, hard_gate, tier, sharpe, fitness, turnover,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("E1", "A1", "PASS", "A", 1.5, 1.1, 0.3, now),
        )
        conn.execute(
            "UPDATE expression_candidates SET alpha_id = ? WHERE id = ?",
            ("A1", candidate["id"]),
        )
    payload = generator_feedback.summary(config, days=30)
    stats = payload["by_pattern"]["revision"]
    assert stats["generated"] == 1
    assert stats["evaluated"] == 1
    assert stats["tier_ab"] == 1
    assert stats["submittable"] == 1
    assert generator_feedback.pattern_bonus(
        payload["by_pattern"], "revision", min_evaluated=1
    ) > 0


def test_runtime_control_roundtrip(config):
    assert runtime_control.research_enabled(config) is True
    runtime_control.write_state(
        config,
        runtime={
            "quota_mode": "slow",
            "batch_concurrency_cap": 2,
            "research_enabled": False,
            "superalpha_enabled": False,
            "reason": "test",
        },
        reason="test",
    )
    assert runtime_control.batch_concurrency_cap(config) == 2
    assert runtime_control.research_enabled(config) is False
    assert runtime_control.superalpha_enabled(config) is False


def test_chinese_idea_uses_agent_keywords(config, monkeypatch):
    import wq_factory.agents.service as agent_service

    monkeypatch.setattr(
        agent_service,
        "run_idea_keywords",
        lambda cfg, payload: {"keywords": ["analyst", "estimate revision"]},
    )
    keywords = extract_search_keywords(config, "分析师预期修正能预测未来收益")
    assert keywords == ["analyst", "estimate revision"]


def test_director_runs_in_background_and_writes_runtime(config, monkeypatch):
    from wq_factory.scheduler import Scheduler

    config.data.setdefault("director", {}).update(
        {"enabled": True, "interval_seconds": 1800, "timeout_seconds": 5}
    )
    config.data.setdefault("agents", {})["enabled"] = True
    monkeypatch.setattr("wq_factory.scheduler.llm_allowed", lambda cfg: True)
    scheduler = Scheduler(config, dry_run=False)
    monkeypatch.setattr(
        "wq_factory.scheduler.run_director",
        lambda cfg, context, timeout=None: {
            "focus": "test focus",
            "reason": "quota is healthy",
            "runtime": {
                "quota_mode": "slow",
                "batch_concurrency_cap": 2,
                "research_enabled": False,
                "superalpha_enabled": True,
                "reason": "slow down",
            },
        },
    )
    result = scheduler.maybe_schedule_director()
    assert result and result.get("scheduled") is True
    assert scheduler._director_future is not None
    scheduler._director_future.result(timeout=5)
    state = runtime_control.read_state(config)
    assert state["runtime"]["quota_mode"] == "slow"
    assert state["runtime"]["batch_concurrency_cap"] == 2
    assert state["runtime"]["research_enabled"] is False
    assert runtime_control.is_hold(config) is False
    scheduler.stop()

