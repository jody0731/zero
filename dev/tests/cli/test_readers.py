"""The CLI and eval reader consume the same session log."""

import importlib.util
from pathlib import Path

# This copy of ZERO's folder
ZERO = Path(__file__).resolve().parents[3]


def test_last_turn_reads_logged_settings_and_latest_turn(scripted):
    # evalkit/agent.py loaded by its path, so no other generation's `agent`
    # stands in
    spec = importlib.util.spec_from_file_location(
        "agent_reader", ZERO / "dev/evalkit/agent.py"
    )
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    session, _ = scripted([{"content": "first"}, {"content": "second"}])
    session.run_turn("one")
    session.run_turn("two")
    session.settings["price"] = [99, 99, 99]
    turn, settings = agent.last_turn(session.log.records())
    assert turn["question"] == "two" and turn["answer"] == "second"
    assert settings["price"] is None
    assert [t["answer"] for t in agent.turns(session.log.records())] == [
        "first", "second",
    ]
