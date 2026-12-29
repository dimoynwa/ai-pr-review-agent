"""Contract for the insert-only ``agent_events`` writer (FR-20, NFR-3, NFR-7).

Needs ``docker compose up -d --wait db redis``. Every test gets a fresh
throwaway database. ``TEST_DATABASE_URL`` points at the server's maintenance
database (default ``postgresql://postgres:postgres@localhost:55432/postgres``).
"""

from __future__ import annotations

import asyncio
import os
from urllib.parse import urlsplit

import asyncpg
import pytest

import app.events as events
from app.db import apply_schema
from app.events import (
    events_for_review,
    main,
    record_event,
    tail,
    today_spend,
)
from tests.conftest import REQUIRED_SETTINGS

ADMIN_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost:55432/postgres"
)
TEST_DB = "ai_pr_review_test_events"


async def _recreate_test_database() -> None:
    admin = await asyncpg.connect(ADMIN_URL)
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {TEST_DB}")
    finally:
        await admin.close()


@pytest.fixture
def db_url() -> str:
    asyncio.run(_recreate_test_database())
    return urlsplit(ADMIN_URL)._replace(path=f"/{TEST_DB}").geturl()


async def _connect(db_url: str) -> asyncpg.Connection:
    conn = await asyncpg.connect(db_url)
    await apply_schema(conn, 256)
    return conn


async def _insert_review(conn: asyncpg.Connection, head_sha: str = "abc123") -> int:
    return await conn.fetchval(
        "INSERT INTO reviews (project_id, project_path, mr_iid, head_sha)"
        " VALUES (1, 'group/project', 7, $1) RETURNING id",
        head_sha,
    )


@pytest.mark.asyncio
async def test_review_and_ingestion_events_roundtrip(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        review_id = await _insert_review(conn)
        await record_event(
            conn,
            review_id=review_id,
            project="group/project",
            agent="security",
            type="llm.call",
            model="openai:gpt-4o-mini",
            tokens_in=120,
            tokens_out=45,
            cost_usd=0.00123,
            latency_ms=880,
            outcome="ok",
        )
        await record_event(
            conn,
            project="group/project",
            agent="ingest",
            type="embedding.call",
            model="openai:text-embedding-3-large",
            tokens_in=900,
            cost_usd=0.004,
            latency_ms=210,
            outcome="ok",
        )

        rows = await events_for_review(conn, review_id)
        assert len(rows) == 1
        row = rows[0]
        assert (row["project"], row["agent"], row["event_type"], row["model"]) == (
            "group/project",
            "security",
            "llm.call",
            "openai:gpt-4o-mini",
        )
        assert (row["tokens_in"], row["tokens_out"], row["latency_ms"]) == (120, 45, 880)
        assert float(row["cost_usd"]) == pytest.approx(0.00123)
        assert row["outcome"] == "ok"
        assert row["ts"] is not None

        everything = await tail(conn)
        ingestion = [r for r in everything if r["review_id"] is None]
        assert len(ingestion) == 1
        assert ingestion[0]["event_type"] == "embedding.call"
        assert ingestion[0]["agent"] == "ingest"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_error_text_is_redacted_before_storage(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        bearer = "sk-live-abcdef123456"
        api_key = "sk-proj-abcdef987654"
        await record_event(
            conn,
            project="group/project",
            type="publish.error",
            outcome=(
                f"error: 401 from GitLab (Authorization: Bearer {bearer},"
                f" api_key={api_key})"
            ),
        )
        stored = (await tail(conn))[0]["outcome"]
        assert bearer not in stored
        assert api_key not in stored
        assert "Bearer ***" in stored
        assert "api_key=sk-***" in stored
        assert stored.startswith("error: 401")  # still useful as an error message
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_detail_is_stored_as_jsonb(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        await record_event(conn, project="p", type="llm.call",
                           detail={"prompt_version": "security@1"})
        await record_event(conn, project="p", type="gitlab.call")
        rows = await conn.fetch(
            "SELECT detail->>'prompt_version' AS version FROM agent_events ORDER BY ts")
        assert [r["version"] for r in rows] == ["security@1", None]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_today_spend_sums_today_only_in_utc(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        assert await today_spend(conn) == 0
        await record_event(conn, project="group/project", type="llm.call", cost_usd=0.25)
        await record_event(conn, project="group/project", type="llm.call", cost_usd=0.5)
        await conn.execute(
            "INSERT INTO agent_events (ts, project, event_type, cost_usd)"
            " VALUES (date_trunc('day', now(), 'UTC') - interval '1 second',"
            " 'group/project', 'llm.call', 9)",
        )
        assert await today_spend(conn) == pytest.approx(0.75)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_tail_is_newest_first_and_honours_limit(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        for number in range(3):
            await record_event(
                conn,
                project="group/project",
                type="gate.decision",
                outcome=f"event {number}",
            )
        rows = await tail(conn, limit=2)
        assert len(rows) == 2
        assert [row["outcome"] for row in rows] == ["event 2", "event 1"]
        assert len(await tail(conn)) == 3
    finally:
        await conn.close()


def test_writer_exposes_no_update_or_delete_path() -> None:
    for name in ("update_event", "delete_event", "update", "delete"):
        assert not hasattr(events, name)


def test_manual_check_prints_redacted_table(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in {**REQUIRED_SETTINGS, "database_url": db_url}.items():
        monkeypatch.setenv(name.upper(), value)
    assert main(["demo"]) == 0
    assert main(["tail"]) == 0
    out = capsys.readouterr().out
    for column in (
        "ts",
        "review_id",
        "project",
        "agent",
        "event_type",
        "model",
        "tokens_in",
        "tokens_out",
        "cost_usd",
        "latency_ms",
        "outcome",
    ):
        assert column in out
    assert "Bearer ***" in out
    assert "sk-demo" not in out  # the fake credentials are never printed
    assert "postgres:postgres" not in out  # the connection secret is never printed
