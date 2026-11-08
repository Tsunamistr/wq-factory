import json
import os

from wq_factory.agents.state import (
    cleanup_agent_states,
    parse_agent_state_path,
    read_agent_states,
)


def test_parse_agent_state_path():
    from pathlib import Path

    pid, thread = parse_agent_state_path(
        Path("/tmp/agent_state-123-wq-research-a.json")
    )
    assert pid == 123
    assert thread == "wq-research-a"
    pid, thread = parse_agent_state_path(Path("/tmp/agent_state-456.json"))
    assert pid == 456
    assert thread is None


def test_read_agent_states_drops_dead_pids(config):
    live_pid = os.getpid()
    live = config.data_dir / f"agent_state-{live_pid}-wq-research-a.json"
    live.write_text(
        json.dumps(
            {
                "agent": "wq-scout",
                "status": "running",
                "started_at": "2026-11-08T05:00:00+00:00",
                "updated_at": "2026-11-08T05:01:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    dead = config.data_dir / "agent_state-999999-wq-research-b.json"
    dead.write_text(
        json.dumps(
            {
                "agent": "wq-hypothesis",
                "status": "running",
                "started_at": "2026-11-08T05:00:00+00:00",
                "updated_at": "2026-11-08T05:01:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    states = read_agent_states(config, live_only=True, cleanup=True)

    assert len(states) == 1
    assert states[0]["pid"] == str(live_pid)
    assert states[0]["thread"] == "wq-research-a"
    assert not dead.exists()


def test_cleanup_agent_states_keeps_live(config):
    live_pid = os.getpid()
    live = config.data_dir / f"agent_state-{live_pid}.json"
    live.write_text("{}", encoding="utf-8")
    dead = config.data_dir / "agent_state-999999.json"
    dead.write_text("{}", encoding="utf-8")

    assert cleanup_agent_states(config) == 1
    assert live.exists()
    assert not dead.exists()
