"""The review graph (FR-6, FR-11, FR-17, FR-20, AC-4, AC-5, AC-6).

``fetch_mr`` -> ``build_context`` -> ``security | quality | tests | docs`` in
parallel -> ``aggregate`` -> ``hitl_gate``, checkpointed in PostgreSQL after
every node under the review id (app.checkpoint). :func:`run_review` resumes a
review from its last completed node, so a restarted worker calls no
specialist twice (AC-5).

- ``fetch_mr`` reads the MR and its per-file diffs; the review is ``running``.
- ``gates`` runs :func:`check_gates` before any LLM call or graph build: an MR
  over ``MAX_DIFF_LINES`` stops as ``skipped_too_large`` (FR-8), a spent daily
  budget as ``budget_exceeded`` (FR-22); ``status_note`` then posts one status
  note straight to the MR (FR-28). A budget stopped later, by a specialist's
  own guard, is caught in the specialist node; ``aggregate`` then routes the
  review to the same note, so the graph and its checkpoint still finish.
- ``fetch_mr`` starts the review through :func:`~app.reviews.start_review`: a
  review whose head the MR has moved past, or that is already superseded,
  stops there as ``superseded``; otherwise it supersedes the MR's older open
  reviews (FR-13). No later state write turns ``superseded`` back.
- ``build_context`` asks :class:`~app.context.GrodeRetriever` for the head and
  base context and stores ``ReviewContext.to_json()`` in ``reviews.context``;
  a graph that cannot be built gives diff-only context (T-35's fallback).
- A specialist that fails is recorded in ``failed_agents`` (FR-11); the review
  goes on and is ``partial``.
- ``aggregate`` filters and deduplicates (FR-12) and stores the kept findings.
- ``hitl_gate`` applies :func:`hitl_state` (FR-14): ``approved`` only with
  ``AUTO_PUBLISH`` on a clean review, otherwise ``pending_approval``.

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
import re
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
import operator
from typing import Annotated, Any, Literal, get_args

import asyncpg
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.aggregate import aggregate
from app.budget import BudgetExceeded, require_budget
from app.checkpoint import thread
from app.config import Settings
from app.context import GrodeRetriever
from app.events import record_event
from app.gitlab import GitLab, line_counts
from app.models import Models
from app.reviews import RUNNABLE, start_review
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


TOO_LARGE_NOTE = ("This merge request changes {lines} lines, more than the {limit} reviewed"
                  " automatically (MAX_DIFF_LINES), so it was not reviewed by the AI review agent.")
BUDGET_NOTE = ("The AI review agent did not review this merge request: today's review budget"
               " (DAILY_BUDGET_USD) is used up. It can be retried once budget is available.")
# The states a review stops in with a status note instead of a review (FR-28).
StopState = Literal["skipped_too_large", "budget_exceeded"]
# The states hitl_gate leaves a finished review in (FR-14).
HitlState = Literal["approved", "pending_approval"]
STATUS_NOTES: dict[StopState, str] = {"skipped_too_large": TOO_LARGE_NOTE, "budget_exceeded": BUDGET_NOTE}
assert set(STATUS_NOTES) == set(get_args(StopState))


def changed_lines(diff: str) -> int:
    """Added plus removed lines of the MR (FR-8)."""
    return sum(sum(line_counts(d["diff"])) for d in split_diff(diff))


async def check_gates(diff: str, pool: asyncpg.Pool, settings: Settings) -> StopState | None:
    """The state a review stops in before any LLM call or graph build, or ``None`` to go on.

    ``skipped_too_large`` over ``MAX_DIFF_LINES`` (FR-8); ``budget_exceeded`` when
    today's spend is at or above ``DAILY_BUDGET_USD`` (FR-22).
    """
    if changed_lines(diff) > settings.max_diff_lines:
        return "skipped_too_large"
    try:
        await require_budget(pool, settings.daily_budget_usd)
    except BudgetExceeded:
        return "budget_exceeded"
    return None


def hitl_state(partial: bool, kept: list[dict[str, Any]], overall_confidence: float,
               settings: Settings) -> HitlState:
    """FR-14: ``approved`` only when ``AUTO_PUBLISH`` is on and the review is not
    partial, has no CRITICAL finding and is confident enough; else ``pending_approval``."""
    clean = (not partial and all(f["severity"] != "CRITICAL" for f in kept)
             and overall_confidence >= settings.hitl_confidence_threshold)
    return "approved" if settings.auto_publish and settings.publish_enabled and clean else "pending_approval"


async def stop_review(pool: asyncpg.Pool, gitlab: GitLab, state: ReviewState, status: StopState,
                      settings: Settings) -> None:
    """End a review in a status-note state: one note on the MR, no findings (FR-28)."""
    body = STATUS_NOTES[status].format(lines=changed_lines(state.get("diff", "")),
                                       limit=settings.max_diff_lines)
    # ponytail: a crash between the post and the state update posts the note again on retry.
    if settings.publish_enabled:  # FR-38: otherwise the state alone records why
        await gitlab.create_note(state["project_id"], state["mr_iid"], body, review_id=state["review_id"])
    await pool.execute("UPDATE reviews SET state = $2, updated_at = now()"
                       " WHERE id = $1 AND state = 'running'", state["review_id"], status)


class GraphState(ReviewState, total=False):
    """ReviewState plus what only the graph's routing reads."""

    # A specialist's budget guard stopped it; parallel branches or-ed together,
    # so aggregate routes the whole review to its budget note (FR-22).
    budget_stopped: Annotated[bool, operator.or_]


Node = Callable[[GraphState], Awaitable[dict[str, Any]]]


def review_graph(saver: BaseCheckpointSaver, pool: asyncpg.Pool, gitlab: GitLab, models: Models,
                 settings: Settings, **run: Any) -> CompiledStateGraph:
    """The FR-6 graph; ``run`` goes to every specialist (timeout, retries, backoff)."""

    def span(name: str, body: Node) -> Node:
        # Annotated GraphState: LangGraph reads a node's input schema from it, and
        # ReviewState would hide budget_stopped from aggregate.
        async def node(state: GraphState) -> dict[str, Any]:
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
        stopped = await start_review(pool, review_id, mr["diff_refs"]["head_sha"], mr["diff_refs"])
        if stopped:  # superseded: the MR has moved on, review nothing
            return {"status": stopped}
        diffs = await gitlab.diffs(project, iid, review_id=review_id)
        return {"head_sha": mr["diff_refs"]["head_sha"], "diff_refs": mr["diff_refs"],
                "diff": unified_diff(diffs)}

    async def gates(state: ReviewState) -> dict[str, Any]:
        stopped = await check_gates(state["diff"], pool, settings)
        return {"status": stopped} if stopped else {}

    async def status_note(state: ReviewState) -> dict[str, Any]:
        await stop_review(pool, gitlab, state, state["status"], settings)
        return {}

    async def build_context(state: ReviewState) -> dict[str, Any]:
        retriever = GrodeRetriever(gitlab, pool, settings, review_id=state["review_id"])
        context = await retriever.retrieve(state["project_id"], state["diff_refs"], split_diff(state["diff"]))
        await pool.execute("UPDATE reviews SET context = $2, updated_at = now() WHERE id = $1",
                           state["review_id"], context.to_json())
        return {"context": context}

    def specialist(agent: str) -> Node:
        node = partial(SPECIALISTS[agent], models=models, **run)

        async def guarded(state: GraphState) -> dict[str, Any]:
            try:
                return await node(state)
            except BudgetExceeded:  # caught here so the graph, and its checkpoint, still end
                return {"budget_stopped": True}
        return guarded

    async def aggregate_node(state: GraphState) -> dict[str, Any]:
        if state.get("budget_stopped"):
            return {"status": "budget_exceeded"}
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
        status = hitl_state(state["partial"], state["kept_findings"], state["overall_confidence"], settings)
        # The worker enqueues the publish job for an approved review. Only a running review gets a
        # final state: one superseded meanwhile keeps it.
        await pool.execute(
            "UPDATE reviews SET state = CASE WHEN state = 'running' THEN $5 ELSE state END,"
            " partial = $2, failed_agents = $3, overall_confidence = $4, updated_at = now() WHERE id = $1",
            state["review_id"], state["partial"], sorted(set(state.get("failed_agents", []))),
            state["overall_confidence"], status)
        return {"status": status}

    graph = StateGraph(GraphState)
    graph.add_node("fetch_mr", span("fetch_mr", fetch_mr))
    graph.add_node("build_context", span("build_context", build_context))
    graph.add_edge(START, "fetch_mr")
    graph.add_node("gates", span("gates", gates))
    graph.add_node("status_note", span("status_note", status_note))
    graph.add_conditional_edges("fetch_mr", lambda s: END if s.get("status") else "gates", [END, "gates"])
    graph.add_conditional_edges("gates", lambda s: "status_note" if s.get("status") else "build_context",
                                ["status_note", "build_context"])
    graph.add_edge("status_note", END)
    for agent in AGENTS:
        graph.add_node(agent, span(agent, specialist(agent)))
        graph.add_edge("build_context", agent)
    graph.add_node("aggregate", span("aggregate", aggregate_node))
    graph.add_node("hitl_gate", span("hitl_gate", hitl_gate))
    graph.add_edge(list(AGENTS), "aggregate")
    graph.add_conditional_edges("aggregate", lambda s: "status_note" if s.get("status") else "hitl_gate",
                                ["status_note", "hitl_gate"])
    graph.add_edge("hitl_gate", END)
    return graph.compile(checkpointer=saver)


async def run_review(graph: CompiledStateGraph, pool: asyncpg.Pool, review_id: int, project_id: int,
                     mr_iid: int, on_node: Callable[[str], None] = lambda name: None) -> ReviewState:
    """Run review ``review_id`` to its end, resuming after its last completed node.

    Every way a review ends, a spent budget included, ends the graph, so its
    checkpoint is finished. A review whose row is no longer queued or running
    (superseded, budget_exceeded, ...) is not run again. A failure that stops
    the whole review (GitLab down) marks it ``failed`` and is raised again.
    """
    config = thread(review_id)
    snapshot = await graph.aget_state(config)
    row_state = await pool.fetchval("SELECT state FROM reviews WHERE id = $1", review_id)
    if (snapshot.values and not snapshot.next) or row_state not in RUNNABLE:
        return {**snapshot.values, "status": row_state}  # finished already
    start = None if snapshot.next else {"review_id": review_id, "project_id": project_id,
                                        "mr_iid": mr_iid, "findings": [], "failed_agents": []}
    try:
        async for update in graph.astream(start, config, stream_mode="updates"):
            for name in update:
                on_node(name)
    except Exception as exc:
        await pool.execute("UPDATE reviews SET state = 'failed', error = $2, updated_at = now()"
                           " WHERE id = $1 AND state = ANY($3::text[])", review_id, f"{type(exc).__name__}: {exc}", list(RUNNABLE))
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
