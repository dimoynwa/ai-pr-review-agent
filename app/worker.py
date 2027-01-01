"""The ARQ worker (FR-4, FR-27, FR-29, NFR-6, AC-18, AC-23, AC-24).

Functions:

- ``review(project_id, project_path, mr_iid, head_sha)``, the job the webhook
  enqueues: it creates the review of that head once (FR-5) and runs the review
  graph (app.graph), which resumes from its last checkpoint. A second job for
  the same head while the first runs returns at once: a session advisory lock
  on the review id lets one job run it, and a killed worker's lock goes with
  its connection, so a restarted worker resumes the review. A shutdown cancels
  the graph once and gives it a few seconds to record the calls it cut short.
- ``publish(review_id)``, enqueued by approval (the API) or by ``review`` when
  ``AUTO_PUBLISH`` approved the review itself: app.publish posts it on the MR.
- ``sweep_stuck``, every minute: a review ``running`` for more than 15 minutes
  is marked ``failed`` (NFR-6).
- ``cleanup``, daily at 03:00 UTC: reviews older than 7 days go with their
  findings and decisions (ON DELETE CASCADE) and their checkpoints, whatever
  their state; so do cached code graphs and ``agent_events`` chunks (FR-27).

On startup it refuses to run when a configured model has no price (Settings,
FR-29) or ``code_chunks`` has another vector size (prepare_database, FR-23).

Manual check (needs ``docker compose up -d db redis``, GitLab and a chat model)::

    uv run arq app.worker.WorkerSettings
    uv run fastapi dev app/api.py
    uv run python -m app.webhook send <MR payload>   # the worker picks the job up
    uv run python -m app.reviews list                # a new review, pending_approval
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable
from contextlib import AsyncExitStack
from typing import Any

import asyncpg
from arq import cron
from arq.connections import RedisSettings

from app.checkpoint import checkpointer, delete_checkpoints
from app.codegraph import delete_graphs_older_than
from app.config import ConfigError, Settings, load_settings
from app.db import prepare_database
from app.gitlab import GitLab
from app.graph import review_graph, run_review
from app.models import Models
from app.publish import publish_review
from app.reviews import create_review

log = logging.getLogger(__name__)

RETENTION_DAYS = 7
STUCK_MINUTES = 15
CANCEL_GRACE_SECONDS = 5


async def startup(ctx: dict[str, Any]) -> None:
    """Check the configuration and the schema, then build the review graph once."""
    settings: Settings = ctx.get("settings") or load_settings()  # unpriced model: ConfigError
    await prepare_database(settings)
    url = settings.database_url.get_secret_value()
    stack = AsyncExitStack()
    pool = await stack.enter_async_context(asyncpg.create_pool(url, min_size=1, max_size=10))
    saver = await stack.enter_async_context(checkpointer(url))
    gitlab = await stack.enter_async_context(GitLab(settings, pool))
    ctx |= {"settings": settings, "stack": stack, "pool": pool, "saver": saver, "gitlab": gitlab,
            "graph": review_graph(saver, pool, gitlab, Models(settings, pool), settings)}


async def shutdown(ctx: dict[str, Any]) -> None:
    if "stack" in ctx:
        await ctx["stack"].aclose()


async def _cancel_once[T](work: Awaitable[T]) -> T:
    """Await ``work`` in its own task; on cancel, cancel it once and wait up to
    CANCEL_GRACE_SECONDS for it, whatever further cancels arrive.

    A shutdown can cancel the job twice (SIGTERM reaches both uv and arq). On the
    second cancel LangGraph stops waiting for its cancelled specialists, the job
    ends and on_shutdown closes the pool before their llm.call and span.end
    writes (FR-20).
    """
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.cancel()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CANCEL_GRACE_SECONDS
        while not task.done() and (left := deadline - loop.time()) > 0:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task}, timeout=left)
        raise


async def review(ctx: dict[str, Any], project_id: int, project_path: str, mr_iid: int,
                 head_sha: str) -> str:
    """Review one MR head; returns the review's final state (or why nothing ran)."""
    pool: asyncpg.Pool = ctx["pool"]
    review_id = await create_review(pool, project_id, {
        "references": {"full": f"{project_path}!{mr_iid}"}, "diff_refs": {"head_sha": head_sha}}, mr_iid)
    # The lock lives as long as this connection: one job per review at a time (AC-3).
    # Its own connection, not the pool's, so concurrent jobs cannot starve the graph.
    conn = await asyncpg.connect(ctx["settings"].database_url.get_secret_value())
    try:
        if not await conn.fetchval("SELECT pg_try_advisory_lock($1)", review_id):
            log.info("review %s is already being run by another job", review_id)
            return "already running"
        state = await _cancel_once(run_review(ctx["graph"], pool, review_id, project_id, mr_iid))
    finally:
        await conn.close()  # releases the lock
    if state.get("status") == "approved":  # AUTO_PUBLISH (FR-14)
        await ctx["redis"].enqueue_job("publish", review_id=review_id)
    return state.get("status") or "unknown"


async def publish(ctx: dict[str, Any], review_id: int) -> str:
    """Publish an approved review on its MR (FR-16, FR-32); returns its state afterwards."""
    return await publish_review(ctx["pool"], ctx["gitlab"], ctx["settings"], review_id)


async def sweep_stuck(ctx: dict[str, Any]) -> int:
    """Mark reviews running for more than 15 minutes ``failed`` (NFR-6, AC-24)."""
    status = await ctx["pool"].execute(
        "UPDATE reviews SET state = 'failed', error = $1, updated_at = now()"
        " WHERE state = 'running' AND started_at < now() - make_interval(mins => $2)",
        f"stuck: running for more than {STUCK_MINUTES} minutes", STUCK_MINUTES)
    return int(status.split()[-1])


async def cleanup(ctx: dict[str, Any]) -> dict[str, int]:
    """Delete everything older than 7 days (FR-27, AC-18); return what went."""
    pool: asyncpg.Pool = ctx["pool"]
    async with pool.acquire() as conn:
        ids = [r["id"] for r in await conn.fetch(
            "DELETE FROM reviews WHERE created_at < now() - make_interval(days => $1) RETURNING id",
            RETENTION_DAYS)]
        graphs = await delete_graphs_older_than(conn, RETENTION_DAYS)
        # The retention policy does this on its own schedule; done here too so the cut is daily.
        chunks = await conn.fetch("SELECT drop_chunks('agent_events', older_than => make_interval(days => $1))",
                                  RETENTION_DAYS)
    await delete_checkpoints(ctx["saver"], ids)
    return {"reviews": len(ids), "code_graphs": graphs, "event_chunks": len(chunks)}


def _redis_settings() -> RedisSettings:
    """From REDIS_URL; a broken configuration is reported by startup, not on import."""
    try:
        url = load_settings().redis_url
    except ConfigError:
        url = Settings.model_fields["redis_url"].default
    return RedisSettings.from_dsn(url)


class WorkerSettings:
    functions = [review, publish]
    cron_jobs = [cron(sweep_stuck, second=0),  # every minute
                 cron(cleanup, hour=3, minute=0)]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = _redis_settings()
    # A review can take minutes; past the stuck limit it is failed anyway.
    job_timeout = (STUCK_MINUTES + 1) * 60
    max_tries = 3
