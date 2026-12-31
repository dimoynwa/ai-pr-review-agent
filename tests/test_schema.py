"""Schema contract against the compose database (AC-1, FR-5, FR-23, FR-27, NFR-7).

Needs ``docker compose up -d --wait db redis``. Every test gets a fresh throwaway
database. ``TEST_DATABASE_URL`` points at the server's maintenance database
(default ``postgresql://postgres:postgres@localhost:55432/postgres``).
"""

from __future__ import annotations

import asyncio
import os
from urllib.parse import urlsplit

import asyncpg
import pytest

from app.config import Settings
from app.db import (
    EXTENSIONS,
    TABLES,
    SchemaError,
    apply_schema,
    check_embedding_dimensions,
    embedding_dimensions,
    main,
    prepare_database,
)
from tests.conftest import REQUIRED_SETTINGS

ADMIN_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost:55432/postgres"
)
TEST_DB = "ai_pr_review_test"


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


def settings_for(db_url: str, **overrides: object) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED_SETTINGS, "database_url": db_url, **overrides})


async def insert_review(conn: asyncpg.Connection, head_sha: str = "abc123") -> int | None:
    return await conn.fetchval(
        "INSERT INTO reviews (project_id, project_path, mr_iid, head_sha)"
        " VALUES (1, 'group/project', 7, $1)"
        " ON CONFLICT (project_id, mr_iid, head_sha) DO NOTHING RETURNING id",
        head_sha,
    )


@pytest.mark.asyncio
async def test_schema_applies_twice(db_url: str) -> None:
    conn = await asyncpg.connect(db_url)
    try:
        await apply_schema(conn, 256)
        await apply_schema(conn, 256)  # idempotent: must not raise

        extensions = {r["extname"] for r in await conn.fetch("SELECT extname FROM pg_extension")}
        assert set(EXTENSIONS) <= extensions
        tables = {
            r["table_name"]
            for r in await conn.fetch(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            )
        }
        assert set(TABLES) <= tables
        hypertables = await conn.fetch(
            "SELECT hypertable_name FROM timescaledb_information.hypertables"
        )
        assert [r["hypertable_name"] for r in hypertables] == ["agent_events"]
        drop_after = await conn.fetchval(
            "SELECT config->>'drop_after' FROM timescaledb_information.jobs"
            " WHERE proc_name = 'policy_retention' AND hypertable_name = 'agent_events'"
        )
        assert drop_after == "7 days"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_review_key_is_unique(db_url: str) -> None:
    conn = await asyncpg.connect(db_url)
    try:
        await apply_schema(conn, 256)
        assert await insert_review(conn) is not None
        assert await insert_review(conn) is None  # same (project, mr, head): no new row
        assert await insert_review(conn, head_sha="def456") is not None
        assert await conn.fetchval("SELECT count(*) FROM reviews") == 2
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                "INSERT INTO reviews (project_id, project_path, mr_iid, head_sha)"
                " VALUES (1, 'group/project', 7, 'abc123')"
            )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_code_graphs_keyed_by_project_and_sha(db_url: str) -> None:
    conn = await asyncpg.connect(db_url)
    try:
        await apply_schema(conn, 256)
        insert = (
            "INSERT INTO code_graphs (project_id, sha, grode_version, graph)"
            " VALUES (1, 'abc123', $1, $2)"
        )
        await conn.execute(insert, "1.0.0", b"\x1f\x8b")
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(insert, "1.0.1", b"\x1f\x8b")
        # A rebuild by another Grode version replaces the row (FR-35).
        await conn.execute(
            insert + " ON CONFLICT (project_id, sha) DO UPDATE"
            " SET grode_version = EXCLUDED.grode_version, graph = EXCLUDED.graph",
            "1.0.1",
            b"\x1f\x8b\x08",
        )
        row = await conn.fetchrow("SELECT grode_version, graph FROM code_graphs")
        assert (row["grode_version"], row["graph"]) == ("1.0.1", b"\x1f\x8b\x08")
        indexes = {
            r["indexname"]
            for r in await conn.fetch("SELECT indexname FROM pg_indexes WHERE tablename = 'code_graphs'")
        }
        assert "code_graphs_created_at_idx" in indexes
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_earlier_schema_gains_graph_cache_and_context(db_url: str) -> None:
    """A database built before T-31 keeps its rows and gains the new objects."""
    conn = await asyncpg.connect(db_url)
    try:
        await apply_schema(conn, 256)
        await conn.execute("DROP TABLE code_graphs; ALTER TABLE reviews DROP COLUMN context")
        review_id = await insert_review(conn)

        await apply_schema(conn, 256)

        await conn.execute(
            "UPDATE reviews SET context = $1::jsonb WHERE id = $2", '{"items": []}', review_id
        )
        assert await conn.fetchval("SELECT context->'items' FROM reviews") == "[]"
        assert await conn.fetchval("SELECT count(*) FROM reviews") == 1
        assert await conn.fetchval("SELECT to_regclass('code_graphs') IS NOT NULL")
        await check_embedding_dimensions(conn, 256)  # the dormant RAG table is untouched
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_embedding_dimension_mismatch_is_refused(db_url: str) -> None:
    conn = await asyncpg.connect(db_url)
    try:
        await apply_schema(conn, 256)
        assert await embedding_dimensions(conn) == 256
        await check_embedding_dimensions(conn, 256)
        await apply_schema(conn, 768)  # an existing table keeps its size
        with pytest.raises(SchemaError) as error:
            await check_embedding_dimensions(conn, 768)
        message = str(error.value)
        assert "256" in message and "768" in message and "ingest --rebuild" in message
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_events_and_decisions_are_insert_only(db_url: str) -> None:
    conn = await asyncpg.connect(db_url)
    try:
        await apply_schema(conn, 256)
        review_id = await insert_review(conn)
        await conn.execute(
            "INSERT INTO agent_events (review_id, project, event_type, cost_usd)"
            " VALUES ($1, 'group/project', 'llm.call', 0.01)",
            review_id,
        )
        await conn.execute(
            "INSERT INTO hitl_decisions (review_id, username, decision) VALUES ($1, 'alice', 'approve')",
            review_id,
        )
        for table in ("agent_events", "hitl_decisions"):
            with pytest.raises(asyncpg.RaiseError, match="insert-only"):
                await conn.execute(f"UPDATE {table} SET review_id = review_id")
        # The 7-day cleanup removes decisions together with their review (FR-27).
        await conn.execute("DELETE FROM reviews WHERE id = $1", review_id)
        assert await conn.fetchval("SELECT count(*) FROM hitl_decisions") == 0
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_closed_value_sets_are_enforced(db_url: str) -> None:
    conn = await asyncpg.connect(db_url)
    try:
        await apply_schema(conn, 256)
        review_id = await insert_review(conn)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("UPDATE reviews SET state = 'partial' WHERE id = $1", review_id)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO findings (review_id, agent_type, severity, category, summary,"
                " file_path, line_start, line_end, confidence, rationale)"
                " VALUES ($1, 'security', 'HIGH', 'bogus', 's', 'a.py', 1, 1, 0.9, 'r')",
                review_id,
            )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_prepare_database_refuses_changed_dimensions(db_url: str) -> None:
    await prepare_database(settings_for(db_url))
    await prepare_database(settings_for(db_url))
    with pytest.raises(SchemaError):
        await prepare_database(settings_for(db_url, embedding_dimensions=768))


def test_manual_entry_point_runs_twice(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in {**REQUIRED_SETTINGS, "database_url": db_url}.items():
        monkeypatch.setenv(name.upper(), value)
    assert main() == 0
    assert main() == 0
    out = capsys.readouterr().out
    assert "agent_events (retention: 7 days)" in out
    assert "vector(256)" in out
    assert "postgres:postgres" not in out  # the connection secret is never printed


@pytest.mark.asyncio
async def test_codeatlas_version_column_is_renamed_to_grode_version(db_url: str) -> None:
    """A T-31 database keeps its cached graphs; applying the schema again is a no-op."""
    conn = await asyncpg.connect(db_url)
    try:
        await apply_schema(conn, 256)
        await conn.execute("ALTER TABLE code_graphs RENAME COLUMN grode_version TO codeatlas_version")
        await conn.execute("INSERT INTO code_graphs (project_id, sha, codeatlas_version, graph)"
                           " VALUES (1, 'abc123', '1.0.0', '\\x1f8b')")

        await apply_schema(conn, 256)
        await apply_schema(conn, 256)

        assert await conn.fetchval("SELECT grode_version FROM code_graphs") == "1.0.0"
        columns = {r["column_name"] for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'code_graphs'")}
        assert "codeatlas_version" not in columns
        assert "archive" in columns  # the snapshot column is added to a T-31 table too
    finally:
        await conn.close()
