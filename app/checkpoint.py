"""LangGraph checkpoints in PostgreSQL (FR-6, FR-27, AC-5).

:func:`checkpointer` opens an ``AsyncPostgresSaver`` on ``DATABASE_URL`` and
creates its tables if they are missing (idempotent). A review graph compiled
with it saves ``ReviewState`` after every node under ``thread_id`` = the review
id (:func:`thread`). Invoking the graph again with ``None`` on the same thread
resumes after the last completed node, so a restarted worker does not call
the specialists again (AC-5). :func:`delete_checkpoints` removes the
checkpoints of given reviews (the 7-day retention job, FR-27).

The serializer is strict: besides LangGraph's own safe types it only loads
``ReviewContext`` and ``ContextItem``, whatever ``LANGGRAPH_STRICT_MSGPACK`` says.

Manual check (needs ``docker compose up -d db``)::

    uv run python -m app.checkpoint demo --stop-after specialists   # killed before aggregate
    uv run python -m app.checkpoint demo --resume                   # only aggregate, hitl_gate run
    uv run python -m app.checkpoint list                            # threads, last completed node
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.state import AGENTS, ReviewState

SERDE = JsonPlusSerializer(allowed_msgpack_modules=[
    ("app.review_context", "ReviewContext"),
    ("app.review_context", "ContextItem"),
])


@asynccontextmanager
async def checkpointer(database_url: str) -> AsyncIterator[AsyncPostgresSaver]:
    """A saver on ``database_url`` with its tables in place."""
    async with AsyncPostgresSaver.from_conn_string(database_url, serde=SERDE) as saver:
        await saver.setup()
        yield saver


def thread(review_id: int) -> RunnableConfig:
    """The graph config of a review: its checkpoints live under ``thread_id`` = review id."""
    return {"configurable": {"thread_id": str(review_id)}}


async def delete_checkpoints(saver: AsyncPostgresSaver, review_ids: Iterable[int]) -> None:
    """Delete every checkpoint of ``review_ids``; other reviews' checkpoints stay."""
    for review_id in review_ids:
        await saver.adelete_thread(str(review_id))


async def thread_ids(saver: AsyncPostgresSaver) -> list[str]:
    """Every thread that has a checkpoint."""
    # ponytail: scans all checkpoints; a DISTINCT query if this is ever used on a big table.
    seen: dict[str, None] = {}
    async for item in saver.alist(None):
        seen[item.config["configurable"]["thread_id"]] = None
    return sorted(seen, key=lambda t: (len(t), t))


async def last_completed(graph: CompiledStateGraph, review_id: int) -> tuple[list[str], list[str]]:
    """``(nodes that completed last, nodes still to run)`` of a review's thread."""
    history = [snap async for snap in graph.aget_state_history(thread(review_id), limit=2)]
    if not history:
        return [], []
    pending = sorted(history[0].next)
    done = sorted(history[1].next) if len(history) > 1 else []
    return done, pending


# --- Demo only: a stub review graph (the real one is T-19). -----------------

DEMO_REVIEW_ID = 900_001


def demo_graph(saver: AsyncPostgresSaver, on_run: Callable[[str], None],
               kill_before: str | None = None) -> CompiledStateGraph:
    """The FR-6 node layout with stub nodes; ``on_run(name)`` is called by each node.

    ``kill_before`` names a node that raises before doing anything, as a
    worker killed at that point would leave the thread.
    """

    def node(name: str, update: Callable[[ReviewState], dict[str, Any]]):
        async def run(state: ReviewState) -> dict[str, Any]:
            if name == kill_before:
                raise WorkerKilled(name)
            on_run(name)
            return update(state)
        return run

    def specialist(agent: str) -> Callable[[ReviewState], dict[str, Any]]:
        return lambda state: {"findings": [{"agent_type": agent, "summary": f"{agent} finding"}]}

    graph = StateGraph(ReviewState)
    graph.add_node("fetch_mr", node("fetch_mr", lambda s: {"diff": "+ code"}))
    graph.add_node("build_context", node("build_context", lambda s: {}))
    graph.add_edge(START, "fetch_mr")
    graph.add_edge("fetch_mr", "build_context")
    for agent in AGENTS:
        graph.add_node(agent, node(agent, specialist(agent)))
        graph.add_edge("build_context", agent)
    graph.add_node("aggregate", node("aggregate", lambda s: {
        "kept_findings": s["findings"], "overall_confidence": 1.0}))
    graph.add_node("hitl_gate", node("hitl_gate", lambda s: {
        "partial": bool(s.get("failed_agents")), "status": "pending_approval"}))
    graph.add_edge(list(AGENTS), "aggregate")
    graph.add_edge("aggregate", "hitl_gate")
    graph.add_edge("hitl_gate", END)
    return graph.compile(checkpointer=saver)


class WorkerKilled(RuntimeError):
    """Demo/test stand-in for a worker that died before running a node."""


def demo_input(review_id: int = DEMO_REVIEW_ID) -> ReviewState:
    from app.review_context import sample

    return {"review_id": review_id, "project_id": 1, "mr_iid": 1, "head_sha": "abc",
            "diff_refs": {}, "context": sample(), "findings": [], "failed_agents": []}


async def _run(args: argparse.Namespace) -> int:
    from app.config import load_settings

    url = load_settings().database_url.get_secret_value()
    async with checkpointer(url) as saver:
        if args.command == "list":
            graph = demo_graph(saver, print)
            ids = await thread_ids(saver)
            if not ids:
                print("no checkpointed threads")
            for tid in ids:
                done, pending = await last_completed(graph, int(tid))
                print(f"thread {tid:<10} last completed: {', '.join(done) or '-':<30} "
                      f"next: {', '.join(pending) or '(finished)'}")
            return 0

        def ran(name: str) -> None:
            print(f"  ran {name}", flush=True)

        config = thread(DEMO_REVIEW_ID)
        if args.resume:
            print(f"resuming thread {DEMO_REVIEW_ID}")
            state = await demo_graph(saver, ran).ainvoke(None, config)
        else:
            await delete_checkpoints(saver, [DEMO_REVIEW_ID])
            print(f"starting thread {DEMO_REVIEW_ID}")
            graph = demo_graph(saver, ran, "aggregate" if args.stop_after else None)
            try:
                state = await graph.ainvoke(demo_input(), config)
            except WorkerKilled:
                print("stopped after specialists: worker killed before aggregate; "
                      "run 'demo --resume'", flush=True)
                os._exit(0)  # die like a killed worker: no cleanup, the checkpoint stays
        print(f"status={state.get('status')}  kept findings={len(state.get('kept_findings', []))}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.checkpoint",
                                     description="LangGraph checkpoints in PostgreSQL (demo).")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="run the stub review graph on a checkpointed thread")
    mode = demo.add_mutually_exclusive_group()
    mode.add_argument("--stop-after", choices=["specialists"],
                      help="kill the run after the parallel specialist nodes")
    mode.add_argument("--resume", action="store_true", help="resume the interrupted thread")
    sub.add_parser("list", help="checkpointed threads and the last completed node of each")
    return asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
