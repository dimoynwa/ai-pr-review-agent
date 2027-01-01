"""Contract for the ARQ worker (FR-4, FR-27, FR-29, NFR-6, AC-3, AC-18, AC-23, AC-24).

Needs ``docker compose up -d --wait db redis``. The review job runs the real
review graph against the fake GitLab and chat model of tests/test_graph.py.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import asyncpg
import httpx
import pytest
from pydantic import SecretStr

from app.checkpoint import checkpointer, thread
from app.config import ConfigError, Settings
from app.db import apply_schema
from app.gitlab import GitLab
from app.graph import review_graph
from app.models import Models
from app.worker import WorkerSettings, cleanup, review, startup, sweep_stuck
from tests.conftest import REQUIRED_SETTINGS
from tests.test_codegraph import HEAD, PROJECT
from tests.test_graph import ANSWERS, IID, AgentModel, FakeGitLab
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture

PATH = "acme/orders"


async def _with_worker(url: str, settings: Settings, model: AgentModel, body) -> Any:
    """``body(ctx)`` with a worker context built like startup's, on the fakes."""
    async with asyncpg.create_pool(url, min_size=1, max_size=10) as pool, checkpointer(url) as saver:
        async with pool.acquire() as conn:
            await apply_schema(conn, 256)
        settings = settings.model_copy(update={"grode_timeout_seconds": 120, "database_url": SecretStr(url)})
        async with GitLab(settings, pool, backoff=0, transport=httpx.MockTransport(FakeGitLab())) as gitlab:
            ctx = {"pool": pool, "saver": saver, "settings": settings,
                   "graph": review_graph(saver, pool, gitlab, Models(settings, pool, chat_model=model),
                                         settings, backoff=0)}
            return await body(ctx)


async def _fetch(url: str, query: str, *args: Any) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(url)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


def test_review_job_creates_the_review_and_waits_for_approval(db_url: str, settings) -> None:  # noqa: F811
    model = AgentModel(ANSWERS)
    status = asyncio.run(_with_worker(db_url, settings, model,
                                      lambda ctx: review(ctx, PROJECT, PATH, IID, HEAD)))
    assert status == "pending_approval" and len(model.calls) == 4
    [row] = asyncio.run(_fetch(db_url, "SELECT project_path, mr_iid, head_sha, state FROM reviews"))
    assert (row["project_path"], row["mr_iid"], row["head_sha"], row["state"]) == (
        PATH, IID, HEAD, "pending_approval")


def test_two_jobs_for_one_head_run_the_review_once(db_url: str, settings) -> None:  # noqa: F811
    model = AgentModel(ANSWERS)

    async def both(ctx: dict[str, Any]) -> list[str]:
        return list(await asyncio.gather(review(ctx, PROJECT, PATH, IID, HEAD),
                                         review(ctx, PROJECT, PATH, IID, HEAD)))

    statuses = asyncio.run(_with_worker(db_url, settings, model, both))
    assert sorted(statuses) == ["already running", "pending_approval"]
    assert len(model.calls) == 4  # the specialists ran once
    assert len(asyncio.run(_fetch(db_url, "SELECT id FROM reviews"))) == 1

    again = AgentModel(ANSWERS)  # a later duplicate finds the review finished
    assert asyncio.run(_with_worker(db_url, settings, again,
                                    lambda ctx: review(ctx, PROJECT, PATH, IID, HEAD))) == "pending_approval"
    assert again.calls == []


def test_job_cancelled_twice_still_records_the_cancelled_calls(db_url: str, settings) -> None:  # noqa: F811
    """A shutdown can cancel the job twice (SIGTERM reaches uv and arq) and then
    closes the pool: each interrupted specialist call must be recorded by then (FR-20)."""
    model = AgentModel(dict.fromkeys(ANSWERS, "hang"))

    async def stop_twice(ctx: dict[str, Any]) -> None:
        job = asyncio.create_task(review(ctx, PROJECT, PATH, IID, HEAD))
        while model.running < 4:
            await asyncio.sleep(0.01)
        job.cancel()
        await asyncio.sleep(0)  # one loop step apart: two signal handlers, two cancels
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        # leaving _with_worker closes the pool at once, as on_shutdown does

    asyncio.run(_with_worker(db_url, settings, model, stop_twice))
    rows = asyncio.run(_fetch(db_url, "SELECT agent, event_type, outcome FROM agent_events"
                                      " WHERE event_type IN ('llm.call', 'span.end')"
                                      " AND agent IN ('docs', 'quality', 'security', 'tests')"))
    assert sorted((r["event_type"], r["agent"], r["outcome"]) for r in rows) == sorted(
        [("llm.call", a, "error: cancelled") for a in ANSWERS]
        + [("span.end", a, "error: CancelledError") for a in ANSWERS])
    [state] = asyncio.run(_fetch(db_url, "SELECT state FROM reviews"))
    assert state["state"] == "running"  # left for the next try to resume


def test_sweep_fails_only_reviews_running_too_long(db_url: str, settings) -> None:  # noqa: F811
    async def body(ctx: dict[str, Any]) -> int:
        for iid, minutes in ((1, 16), (2, 5)):
            await ctx["pool"].execute(
                "INSERT INTO reviews (project_id, project_path, mr_iid, head_sha, state, started_at)"
                " VALUES ($1, $2, $3, $4, 'running', now() - make_interval(mins => $5))",
                PROJECT, PATH, iid, HEAD, minutes)
        return await sweep_stuck(ctx)

    assert asyncio.run(_with_worker(db_url, settings, AgentModel({}), body)) == 1
    rows = asyncio.run(_fetch(db_url, "SELECT mr_iid, state, error FROM reviews ORDER BY mr_iid"))
    assert [(r["mr_iid"], r["state"]) for r in rows] == [(1, "failed"), (2, "running")]
    assert "more than 15 minutes" in rows[0]["error"]


def test_cleanup_removes_what_is_older_than_seven_days(db_url: str, settings) -> None:  # noqa: F811
    async def body(ctx: dict[str, Any]) -> dict[str, int]:
        pool, saver = ctx["pool"], ctx["saver"]
        ids = {}
        for iid, days in ((1, 8), (2, 1)):
            ids[days] = await pool.fetchval(
                "INSERT INTO reviews (project_id, project_path, mr_iid, head_sha, state, created_at)"
                " VALUES ($1, $2, $3, $4, 'pending_approval', now() - make_interval(days => $5)) RETURNING id",
                PROJECT, PATH, iid, f"{days:040d}", days)
            await pool.execute(
                "INSERT INTO findings (review_id, agent_type, severity, category, summary, file_path,"
                " line_start, line_end, confidence, rationale) VALUES ($1, 'security', 'LOW', 'other',"
                " 's', 'A.java', 1, 1, 0.9, 'r')", ids[days])
            await pool.execute("INSERT INTO hitl_decisions (review_id, username, decision) VALUES ($1, 'u', 'reject')",
                               ids[days])
            await pool.execute(
                "INSERT INTO code_graphs (project_id, sha, grode_version, graph, created_at)"
                " VALUES ($1, $2, 'v', '\\x00', now() - make_interval(days => $3))", PROJECT, f"{days:040d}", days)
            await pool.execute(
                "INSERT INTO agent_events (ts, review_id, project, event_type) VALUES"
                " (now() - make_interval(days => $1), $2, 'p', 'test')", days, ids[days])
            # A checkpoint for the review's thread, as the graph leaves it.
            graph = review_graph(saver, pool, None, None, settings)  # type: ignore[arg-type]
            await graph.aupdate_state(thread(ids[days]), {"review_id": ids[days]}, as_node="hitl_gate")
        gone = await cleanup(ctx)
        kept = {days: bool((await saver.aget_tuple(thread(i)))) for days, i in ids.items()}
        return gone | {"checkpoints_kept": kept, "ids": ids}

    out = asyncio.run(_with_worker(db_url, settings, AgentModel({}), body))
    old, new = out["ids"][8], out["ids"][1]
    assert out["reviews"] == 1 and out["code_graphs"] == 1
    assert out["checkpoints_kept"] == {8: False, 1: True}
    for table in ("reviews", "findings", "hitl_decisions"):
        column = "id" if table == "reviews" else "review_id"
        rows = asyncio.run(_fetch(db_url, f"SELECT {column} AS id FROM {table}"))
        assert [r["id"] for r in rows] == [new], table
    assert len(asyncio.run(_fetch(db_url, "SELECT sha FROM code_graphs"))) == 1
    assert [r["review_id"] for r in asyncio.run(_fetch(db_url, "SELECT review_id FROM agent_events"))] == [new]
    assert old != new


def test_startup_refuses_an_unpriced_model_and_accepts_a_zero_price(db_url: str, monkeypatch) -> None:  # noqa: F811
    for name, value in REQUIRED_SETTINGS.items():
        monkeypatch.setenv(name.upper(), str(value.get_secret_value() if isinstance(value, SecretStr) else value))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("CHAT_MODEL", "openai:local-model")
    with pytest.raises(ConfigError, match="no price in MODEL_PRICES for openai:local-model"):
        asyncio.run(startup({}))

    monkeypatch.setenv("MODEL_PRICES", json.dumps({"openai:local-model": [0, 0]}))
    ctx: dict[str, Any] = {}

    async def start_and_stop() -> None:
        await startup(ctx)
        await ctx["stack"].aclose()

    asyncio.run(start_and_stop())
    assert "graph" in ctx


def test_worker_settings() -> None:
    assert [f.__name__ for f in WorkerSettings.functions] == ["review", "publish"]  # no index job (FR-4)
    assert sorted(c.name for c in WorkerSettings.cron_jobs) == ["cron:cleanup", "cron:sweep_stuck"]
    assert WorkerSettings.job_timeout > 15 * 60
