"""Contract for the PostgreSQL checkpointer (FR-6, FR-27, AC-5).

Needs ``docker compose up -d --wait db redis``.
"""

from __future__ import annotations

import asyncio

import pytest

from app.checkpoint import (
    SERDE, WorkerKilled, checkpointer, delete_checkpoints, demo_graph, demo_input,
    last_completed, thread, thread_ids,
)
from app.review_context import ReviewContext, sample
from app.state import AGENTS
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture

FIRST = ["fetch_mr", "build_context", *AGENTS]


async def _interrupt(saver, review_id: int) -> list[str]:
    """Run a review that is killed before ``aggregate``; return the nodes that ran."""
    ran: list[str] = []
    with pytest.raises(WorkerKilled):
        await demo_graph(saver, ran.append, kill_before="aggregate").ainvoke(
            demo_input(review_id), thread(review_id))
    return ran


def test_interrupted_thread_resumes_after_the_last_completed_node(db_url: str) -> None:  # noqa: F811
    async def scenario() -> None:
        async with checkpointer(db_url) as saver:
            assert sorted(await _interrupt(saver, 1)) == sorted(FIRST)
            graph = demo_graph(saver, lambda name: None)
            assert await last_completed(graph, 1) == (sorted(AGENTS), ["aggregate"])
        # A new connection stands in for the restarted worker (AC-5).
        async with checkpointer(db_url) as saver:
            ran: list[str] = []
            state = await demo_graph(saver, ran.append).ainvoke(None, thread(1))
            assert ran == ["aggregate", "hitl_gate"]  # no specialist ran again
            assert state["status"] == "pending_approval"
            assert sorted(f["agent_type"] for f in state["kept_findings"]) == sorted(AGENTS)
            assert isinstance(state["context"], ReviewContext)  # loaded from the checkpoint
            assert state["context"] == sample()
            assert await last_completed(demo_graph(saver, ran.append), 1) == (["hitl_gate"], [])

    asyncio.run(scenario())


def test_delete_removes_only_the_given_reviews_checkpoints(db_url: str) -> None:  # noqa: F811
    async def scenario() -> None:
        async with checkpointer(db_url) as saver:
            for review_id in (1, 2, 3):
                await _interrupt(saver, review_id)
            await delete_checkpoints(saver, [1, 3])
            assert await thread_ids(saver) == ["2"]
            assert await saver.aget_tuple(thread(1)) is None
            assert await saver.aget_tuple(thread(2)) is not None

    asyncio.run(scenario())


def test_setup_is_idempotent(db_url: str) -> None:  # noqa: F811
    async def scenario() -> None:
        for _ in range(2):
            async with checkpointer(db_url) as saver:
                assert await thread_ids(saver) == []

    asyncio.run(scenario())


def test_serializer_round_trips_review_context_in_strict_mode() -> None:
    # SERDE passes an explicit allowlist, so it is strict whatever LANGGRAPH_STRICT_MSGPACK says.
    assert SERDE.loads_typed(SERDE.dumps_typed(sample())) == sample()
