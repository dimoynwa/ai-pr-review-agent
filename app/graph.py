"""The review graph (FR-6, FR-11, FR-17, FR-20, AC-4, AC-5, AC-6).

``fetch_mr`` -> ``build_context`` -> ``security | quality | tests | docs`` in
parallel -> ``aggregate`` -> ``hitl_gate``, checkpointed in PostgreSQL after
every node under the review id (app.checkpoint). :func:`run_review` resumes a
review from its last completed node, so a restarted worker calls no
specialist twice (AC-5).

- ``fetch_mr`` reads the MR and its per-file diffs; the review is ``running``.
- ``build_context`` asks :class:`~app.context.GrodeRetriever` for the head and
  base context and stores ``ReviewContext.to_json()`` in ``reviews.context``;
  a graph that cannot be built gives diff-only context (T-35's fallback).
- A specialist that fails is recorded in ``failed_agents`` (FR-11); the review
  goes on and is ``partial``.
- ``aggregate`` filters and deduplicates (FR-12) and stores the kept findings.
- ``hitl_gate`` leaves the review in ``pending_approval``.

Every node is a span: ``span.start`` and ``span.end`` events (FR-20). The
nodes share an asyncpg pool, as the four specialists write events at once.

Manual check (needs ``docker compose up -d db redis``, GitLab and a chat model)::

    uv run python -m app.graph <project> <iid>
    uv run python -m app.reviews list
    uv run python -m app.reviews show <id>
    uv run python -m app.events tail
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from typing import Any

import asyncpg
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.aggregate import aggregate
from app.checkpoint import thread
from app.config import Settings
from app.context import GrodeRetriever
from app.events import record_event
from app.gitlab import GitLab
from app.models import Models
from app.specialists.docs import docs_node
from app.specialists.quality import quality_node
from app.specialists.security import security_node
from app.specialists.tests import tests_node
from app.state import AGENTS, ReviewState

SPECIALISTS = {"security": security_node, "quality": quality_node, "tests": tests_node,
               "docs": docs_node}
_FILE = re.compile(r"^--- (?:a/(?P<old>.+)|/dev/null)\n\+\+\+ (?:b/(?P<new>.+)|/dev/null)\n", re.MULTILINE)
_FINDING_COLUMNS = ("agent_type", "severity", "category", "summary", "file_path", "line_start",
                    "line_end", "suggestion", "confidence", "rationale", "agreed_agents")


def unified_diff(diffs: list[dict[str, Any]]) -> str:
    """GitLab's per-file diffs as one unified diff, with ``---``/``+++`` file headers."""
    parts = []
    for d in diffs:
        old = "/dev/null" if d.get("new_file") else f"a/{d['old_path']}"
        new = "/dev/null" if d.get("deleted_file") else f"b/{d['new_path']}"
        parts.append(f"--- {old}\n+++ {new}\n{d.get('diff', '').rstrip(chr(10))}\n")
    return "".join(parts)


def split_diff(diff: str) -> list[dict[str, Any]]:
    """:func:`unified_diff` back into per-file diffs, for the context retriever."""
    heads = list(_FILE.finditer(diff))
    files = []
    for head, after in zip(heads, [*heads[1:], None]):
        old, new = head["old"], head["new"]
        files.append({"old_path": old or new, "new_path": new or old, "new_file": old is None,
                      "deleted_file": new is None,
                      "diff": diff[head.end():after.start() if after else len(diff)]})
    return files


Node = Callable[[ReviewState], Awaitable[dict[str, Any]]]


def review_graph(saver: BaseCheckpointSaver, pool: asyncpg.Pool, gitlab: GitLab, models: Models,
                 settings: Settings, **run: Any) -> CompiledStateGraph:
    """The FR-6 graph; ``run`` goes to every specialist (timeout, retries, backoff)."""

    def span(name: str, body: Node) -> Node:
        async def node(state: ReviewState) -> dict[str, Any]:
            where = {"project": str(state["project_id"]), "review_id": state["review_id"], "agent": name}
            await record_event(pool, type="span.start", **where)
            started, outcome = time.monotonic(), "ok"
            try:
                return await body(state)
            except BaseException as exc:
                outcome = f"error: {type(exc).__name__}"
                raise
            finally:
                await record_event(pool, type="span.end", outcome=outcome,
                                   latency_ms=round((time.monotonic() - started) * 1000), **where)
        return node

    async def fetch_mr(state: ReviewState) -> dict[str, Any]:
        project, iid, review_id = state["project_id"], state["mr_iid"], state["review_id"]
        mr = await gitlab.merge_request(project, iid, review_id=review_id)
        diffs = await gitlab.diffs(project, iid, review_id=review_id)
        await pool.execute(
            "UPDATE reviews SET state = 'running', started_at = coalesce(started_at, now()),"
            " diff_refs = $2, updated_at = now() WHERE id = $1", review_id, json.dumps(mr["diff_refs"]))
        return {"head_sha": mr["diff_refs"]["head_sha"], "diff_refs": mr["diff_refs"],
                "diff": unified_diff(diffs)}

    async def build_context(state: ReviewState) -> dict[str, Any]:
        retriever = GrodeRetriever(gitlab, pool, settings, review_id=state["review_id"])
        context = await retriever.retrieve(state["project_id"], state["diff_refs"], split_diff(state["diff"]))
        await pool.execute("UPDATE reviews SET context = $2, updated_at = now() WHERE id = $1",
                           state["review_id"], context.to_json())
        return {"context": context}

    async def aggregate_node(state: ReviewState) -> dict[str, Any]:
        out = aggregate(state["diff"], state["findings"], settings.min_finding_confidence)
        async with pool.acquire() as conn, conn.transaction():
            # Replaced, not appended: a resumed aggregate must not store its findings twice.
            await conn.execute("DELETE FROM findings WHERE review_id = $1", state["review_id"])
            await conn.executemany(
                f"INSERT INTO findings (review_id, {', '.join(_FINDING_COLUMNS)})"
                f" VALUES ($1, {', '.join(f'${i + 2}' for i in range(len(_FINDING_COLUMNS)))})",
                [(state["review_id"], *(f[c] for c in _FINDING_COLUMNS)) for f in out.kept])
        return {"kept_findings": out.kept, "overall_confidence": out.overall_confidence,
                "partial": bool(state.get("failed_agents"))}

    async def hitl_gate(state: ReviewState) -> dict[str, Any]:
        # ponytail: always pending_approval; AUTO_PUBLISH and the other gates are T-20.
        await pool.execute(
            "UPDATE reviews SET state = 'pending_approval', partial = $2, failed_agents = $3,"
            " overall_confidence = $4, updated_at = now() WHERE id = $1",
            state["review_id"], state["partial"], sorted(set(state.get("failed_agents", []))),
            state["overall_confidence"])
        return {"status": "pending_approval"}

    graph = StateGraph(ReviewState)
    graph.add_node("fetch_mr", span("fetch_mr", fetch_mr))
    graph.add_node("build_context", span("build_context", build_context))
    graph.add_edge(START, "fetch_mr")
    graph.add_edge("fetch_mr", "build_context")
    for agent in AGENTS:
        graph.add_node(agent, span(agent, partial(SPECIALISTS[agent], models=models, **run)))
        graph.add_edge("build_context", agent)
    graph.add_node("aggregate", span("aggregate", aggregate_node))
    graph.add_node("hitl_gate", span("hitl_gate", hitl_gate))
    graph.add_edge(list(AGENTS), "aggregate")
    graph.add_edge("aggregate", "hitl_gate")
    graph.add_edge("hitl_gate", END)
    return graph.compile(checkpointer=saver)


async def run_review(graph: CompiledStateGraph, pool: asyncpg.Pool, review_id: int, project_id: int,
                     mr_iid: int, on_node: Callable[[str], None] = lambda name: None) -> ReviewState:
    """Run review ``review_id`` to its end, resuming after its last completed node.

    A failure that stops the whole review (GitLab down, budget stopped) marks it
    ``failed`` with the error and is raised again.
    """
    config = thread(review_id)
    snapshot = await graph.aget_state(config)
    if snapshot.values and not snapshot.next:
        return snapshot.values  # finished already
    start = None if snapshot.next else {"review_id": review_id, "project_id": project_id,
                                        "mr_iid": mr_iid, "findings": [], "failed_agents": []}
    try:
        async for update in graph.astream(start, config, stream_mode="updates"):
            for name in update:
                on_node(name)
    except Exception as exc:
        await pool.execute("UPDATE reviews SET state = 'failed', error = $2, updated_at = now()"
                           " WHERE id = $1", review_id, f"{type(exc).__name__}: {exc}")
        raise
    return (await graph.aget_state(config)).values


async def _run(args: argparse.Namespace) -> int:
    from app.checkpoint import checkpointer
    from app.config import load_settings
    from app.db import apply_schema
    from app.reviews import create_review, format_review
    from app.specialists.security import table

    settings = load_settings()
    url = settings.database_url.get_secret_value()
    async with asyncpg.create_pool(url, min_size=1, max_size=8) as pool, checkpointer(url) as saver:
        async with pool.acquire() as conn:
            await apply_schema(conn, settings.embedding_dimensions)
        async with GitLab(settings, pool) as gitlab:
            mr = await gitlab.merge_request(args.project, args.iid)
            review_id = await create_review(pool, args.project, mr, args.iid)
            print(f"review {review_id}: {mr['title']} @ {mr['diff_refs']['head_sha'][:12]}", flush=True)
            graph = review_graph(saver, pool, gitlab, Models(settings, pool), settings)
            state = await run_review(graph, pool, review_id, args.project, args.iid,
                                     on_node=lambda name: print(f"  done {name}", flush=True))
        print(table(state.get("kept_findings", [])))
        print(await format_review(pool, review_id))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.graph", description=__doc__.splitlines()[0])
    parser.add_argument("project", type=int, help="GitLab project id")
    parser.add_argument("iid", type=int, help="merge request iid")
    return asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
