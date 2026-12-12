"""Database schema: idempotent apply and the embedding-size startup check.

The API and the worker call :func:`prepare_database` on start (FR-25): it applies
``schema.sql`` and refuses to continue when ``code_chunks.embedding`` was created
with a different size than ``EMBEDDING_DIMENSIONS`` (FR-23).

Manual check::

    docker compose up -d db redis
    uv run python -m app.db        # run it twice; the second run must also pass

Prints the extensions, tables, hypertable retention and vector size.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import asyncpg

from app.config import ConfigError, Settings, load_settings

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
EXTENSIONS = ("timescaledb", "vector", "vectorscale")
TABLES = ("agent_events", "code_chunks", "code_graphs", "findings", "hitl_decisions", "reviews")
# Serialises concurrent schema applies when the API and the worker start together.
_SCHEMA_LOCK = 7_301_202_612


class SchemaError(RuntimeError):
    """The database cannot be used with the current configuration."""


def schema_sql(dimensions: int) -> str:
    return SCHEMA_PATH.read_text(encoding="utf-8").replace(
        "{{EMBEDDING_DIMENSIONS}}", str(int(dimensions))
    )


async def connect(settings: Settings) -> asyncpg.Connection:
    return await asyncpg.connect(settings.database_url.get_secret_value())


async def apply_schema(conn: asyncpg.Connection, dimensions: int) -> None:
    """Create everything that is missing; existing objects are left as they are."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _SCHEMA_LOCK)
        await conn.execute(schema_sql(dimensions))


async def embedding_dimensions(conn: asyncpg.Connection) -> int | None:
    """Size of ``code_chunks.embedding`` (pgvector stores it as the type modifier)."""
    return await conn.fetchval(
        "SELECT atttypmod FROM pg_attribute"
        " WHERE attrelid = to_regclass('code_chunks') AND attname = 'embedding'"
    )


async def check_embedding_dimensions(conn: asyncpg.Connection, expected: int) -> None:
    actual = await embedding_dimensions(conn)
    if actual != expected:
        raise SchemaError(
            f"code_chunks.embedding has {actual} dimensions but EMBEDDING_DIMENSIONS={expected}; "
            "run `ingest --rebuild` before starting the API or worker"
        )


async def prepare_database(settings: Settings) -> None:
    """Startup hook for the API and the worker."""
    conn = await connect(settings)
    try:
        await apply_schema(conn, settings.embedding_dimensions)
        await check_embedding_dimensions(conn, settings.embedding_dimensions)
    finally:
        await conn.close()


async def describe(conn: asyncpg.Connection) -> str:
    extensions = await conn.fetch(
        "SELECT extname, extversion FROM pg_extension WHERE extname = ANY($1) ORDER BY extname",
        list(EXTENSIONS),
    )
    tables = await conn.fetch(
        "SELECT table_name FROM information_schema.tables"
        " WHERE table_schema = 'public' AND table_name = ANY($1) ORDER BY table_name",
        list(TABLES),
    )
    retention = await conn.fetch(
        "SELECT h.hypertable_name, j.config->>'drop_after' AS drop_after"
        " FROM timescaledb_information.hypertables h"
        " LEFT JOIN timescaledb_information.jobs j"
        "   ON j.hypertable_name = h.hypertable_name AND j.proc_name = 'policy_retention'"
        " ORDER BY h.hypertable_name"
    )
    rows = [
        ("database", await conn.fetchval("SELECT current_database()")),
        ("extensions", ", ".join(f"{r['extname']} {r['extversion']}" for r in extensions)),
        ("tables", ", ".join(r["table_name"] for r in tables)),
        ("hypertables", ", ".join(
            f"{r['hypertable_name']} (retention: {r['drop_after'] or 'none'})" for r in retention
        )),
        ("embedding", f"vector({await embedding_dimensions(conn)})"),
    ]
    return "\n".join(f"{name:<12} {value}" for name, value in rows)


async def _main(settings: Settings) -> None:
    conn = await connect(settings)
    try:
        await apply_schema(conn, settings.embedding_dimensions)
        print("schema applied")
        print(await describe(conn))
        await check_embedding_dimensions(conn, settings.embedding_dimensions)
        print(f"{'check':<12} matches EMBEDDING_DIMENSIONS={settings.embedding_dimensions}")
    finally:
        await conn.close()


def main() -> int:
    try:
        asyncio.run(_main(load_settings()))
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    except (SchemaError, OSError, asyncpg.PostgresError) as exc:
        print(f"database error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
