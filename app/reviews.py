"""Reviews and their findings, as stored by the review graph (FR-5, FR-6, FR-34).

:func:`create_review` returns the review of an MR head, creating its row once
(the ``(project_id, mr_iid, head_sha)`` key, FR-5); :func:`supersede_older`
stops the older unpublished reviews of the MR (FR-13). :func:`format_review`
shows a review: its row, its findings and a summary of its review context
(changed methods and their callers).

Manual check (needs ``docker compose up -d db``)::

    uv run python -m app.reviews list
    uv run python -m app.reviews show <id>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from typing import Any

import asyncpg

from app.review_context import ReviewContext


async def create_review(pool: asyncpg.Pool | asyncpg.Connection, project_id: int,
                        mr: dict[str, Any], mr_iid: int) -> int:
    """The id of the review of ``mr``'s head; the row is created on first call."""
    path = mr.get("references", {}).get("full", "").rsplit("!", 1)[0] or str(project_id)
    return await pool.fetchval(
        "INSERT INTO reviews (project_id, project_path, mr_iid, head_sha, diff_refs)"
        " VALUES ($1, $2, $3, $4, $5) ON CONFLICT (project_id, mr_iid, head_sha)"
        " DO UPDATE SET updated_at = now() RETURNING id",
        project_id, path, mr_iid, mr["diff_refs"]["head_sha"], json.dumps(mr["diff_refs"]))


# Older reviews that a new head stops: none of these has been published (FR-13).
SUPERSEDABLE = ("queued", "running", "pending_approval", "approved", "publish_failed")


async def supersede_older(pool: asyncpg.Pool | asyncpg.Connection, project_id: int, mr_iid: int,
                          head_sha: str) -> int:
    """Mark the MR's unpublished reviews of other heads ``superseded``; return how many."""
    status = await pool.execute(
        "UPDATE reviews SET state = 'superseded', updated_at = now()"
        " WHERE project_id = $1 AND mr_iid = $2 AND head_sha <> $3 AND state = ANY($4::text[])",
        project_id, mr_iid, head_sha, list(SUPERSEDABLE))
    return int(status.split()[-1])


# The states a review may start or resume from; any other state is final for the graph.
RUNNABLE = ("queued", "running")


async def start_review(pool: asyncpg.Pool, review_id: int, current_head: str,
                       diff_refs: dict[str, str]) -> str | None:
    """Put the review in ``running`` and supersede the MR's older reviews; return
    the state that stops it instead (FR-13).

    A review that is no longer queued or running (superseded meanwhile) stays as
    it is. A review whose head is not the MR's current head is stale: it becomes
    ``superseded`` and never supersedes the newer one. The row is locked, so a
    concurrent :func:`supersede_older` waits for this decision.
    """
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT project_id, mr_iid, head_sha, state FROM reviews"
                                  " WHERE id = $1 FOR UPDATE", review_id)
        if row["state"] not in RUNNABLE:
            return row["state"]
        if row["head_sha"] != current_head:
            await conn.execute("UPDATE reviews SET state = 'superseded', updated_at = now()"
                               " WHERE id = $1", review_id)
            return "superseded"
        await conn.execute(
            "UPDATE reviews SET state = 'running', started_at = coalesce(started_at, now()),"
            " diff_refs = $2, updated_at = now() WHERE id = $1", review_id, json.dumps(diff_refs))
        await supersede_older(conn, row["project_id"], row["mr_iid"], row["head_sha"])
    return None


def context_summary(raw: str | None) -> str:
    """Changed methods of a stored context, each with the callers it shows."""
    if raw is None:
        return "context: none"
    context = ReviewContext.from_json(raw)
    lines = [f"context: source={context.source} items={len(context.items)} capped={context.capped}"]
    for item in context.items:
        lines.append(f"  {item.kind:7} {item.title}")
        lines += [f"           {line[4:]}" for line in item.text.splitlines()
                  if line.startswith(("--- caller", "--- surviving caller"))]
        lines += [f"           {line}" for line in item.text.splitlines()
                  if item.kind == "note" or line.startswith("note: no static callers")]
    lines += [f"  omitted {title}" for title in context.omitted]
    return "\n".join(lines)


async def format_review(pool: asyncpg.Pool | asyncpg.Connection, review_id: int) -> str:
    from app.specialists.security import table

    row = await pool.fetchrow("SELECT * FROM reviews WHERE id = $1", review_id)
    if row is None:
        return f"no review {review_id}"
    findings = await pool.fetch("SELECT * FROM findings WHERE review_id = $1 ORDER BY id", review_id)
    head = (f"review {row['id']}  {row['project_path']}!{row['mr_iid']} @ {row['head_sha'][:12]}\n"
            f"state={row['state']} partial={row['partial']} failed_agents={list(row['failed_agents'])}"
            f" overall_confidence={row['overall_confidence']}")
    if row["error"]:
        head += f"\nerror: {row['error']}"
    agreed = [f"  {f['agent_type']} {f['file_path']}:{f['line_start']} agreed_agents={list(f['agreed_agents'])}"
              for f in findings if f["agreed_agents"]]
    parts = [head, f"findings ({len(findings)})", table([dict(f) for f in findings]), *agreed,
             context_summary(row["context"])]
    return "\n".join(parts)


async def list_reviews(pool: asyncpg.Pool | asyncpg.Connection, limit: int = 20) -> str:
    rows = await pool.fetch(
        "SELECT r.*, (SELECT count(*) FROM findings f WHERE f.review_id = r.id) AS findings"
        " FROM reviews r ORDER BY r.id DESC LIMIT $1", limit)
    if not rows:
        return "no reviews"
    lines = [f"{'ID':>5}  {'MR':<40} {'HEAD':<12} {'STATE':<17} {'PARTIAL':<7} {'FINDINGS':>8}  CREATED"]
    lines += [f"{r['id']:>5}  {r['project_path'] + '!' + str(r['mr_iid']):<40} {r['head_sha'][:12]:<12}"
              f" {r['state']:<17} {str(r['partial']):<7} {r['findings']:>8}  {r['created_at']:%Y-%m-%d %H:%M}"
              for r in rows]
    return "\n".join(lines)


async def _run(args: argparse.Namespace) -> int:
    from app.config import load_settings
    from app.db import apply_schema, connect

    settings = load_settings()
    conn = await connect(settings)
    try:
        await apply_schema(conn, settings.embedding_dimensions)
        print(await (list_reviews(conn) if args.command == "list" else format_review(conn, args.id)))
    finally:
        await conn.close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.reviews", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="the latest reviews")
    show = sub.add_parser("show", help="a review, its findings and its review context")
    show.add_argument("id", type=int)
    return asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
