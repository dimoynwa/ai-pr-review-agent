"""Parallel specialist branches merge into one ReviewState (FR-6, FR-11)."""

from __future__ import annotations

from app.review_context import sample
from app.state import AGENTS, main, __stub_graph

START_STATE = {"review_id": 1, "context": sample(), "findings": [], "failed_agents": []}


def test_parallel_branches_append_and_one_failure_makes_it_partial() -> None:
    state = __stub_graph(fail="docs").invoke(START_STATE)
    assert sorted(f["agent_type"] for f in state["findings"]) == ["quality", "security", "tests"]
    assert state["failed_agents"] == ["docs"]
    assert state["partial"] is True
    assert state["context"] == sample()  # the review context passes through untouched


def test_no_failure_is_not_partial() -> None:
    state = __stub_graph().invoke(START_STATE)
    assert len(state["findings"]) == len(AGENTS)
    assert state["failed_agents"] == [] and state["partial"] is False


def test_demo(capsys) -> None:
    assert main() == 0
    out = capsys.readouterr().out
    assert "failed_agents=['docs']" in out and "partial=True" in out
