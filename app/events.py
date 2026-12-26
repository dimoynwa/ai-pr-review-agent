"""Insert-only ``agent_events`` writer and its read helpers (FR-20, NFR-3, NFR-7).

Application code appends events through :func:`record_event`; there is no update
or delete counterpart, and ``schema.sql`` rejects both with a trigger. Free text
is redacted before it is stored, so a Bearer token or API key inside a provider
error never reaches the table.

Manual check::

    docker compose up -d db redis
    uv run python -m app.events demo
    uv run python -m app.events tail

``demo`` appends one event with every field set (its outcome holds fake
credentials) and ``tail`` prints the latest events as a table, redaction included.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Sequence
from datetime import timezone

import asyncpg

from app.config import ConfigError, Settings, load_settings
from app.db import apply_schema, connect

# ponytail: fixed token shapes only; T-06's mask_secrets adds private keys,
# AWS keys and high-entropy strings once callers share one masker.
_REDACTIONS = (
    (re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE), "Bearer ***"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{8,}"), "glpat-***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "sk-***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA***"),
)

_COLUMNS = (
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
)


def redact(text: str | None) -> str | None:
    """Mask tokens and keys in free text; ``None`` stays ``None``."""
    if not text:
        return text
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


async def record_event(
    conn: asyncpg.Connection,
    *,
    project: str,
    type: str,
    review_id: int | None = None,
    agent: str | None = None,
    model: str | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    cost_usd: float = 0,
    latency_ms: int | None = None,
    outcome: str | None = None,
    detail: dict[str, object] | None = None,
) -> None:
    """Append one event. There is deliberately no update or delete counterpart.

    ``detail`` goes to the ``detail`` jsonb column, for structured extras such
    as ``{"prompt_version": "security@1"}`` on an ``llm.call`` (FR-10).
    """
    await conn.execute(
        "INSERT INTO agent_events"
        " (review_id, project, agent, event_type, model,"
        "  tokens_in, tokens_out, cost_usd, latency_ms, outcome, detail)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb)",
        review_id,
        project,
        agent,
        type,
        model,
        tokens_in,
        tokens_out,
        cost_usd,
        latency_ms,
        redact(outcome),
        None if detail is None else json.dumps(detail),
    )


async def tail(conn: asyncpg.Connection, limit: int = 20) -> list[asyncpg.Record]:
    """Most recent events first."""
    return await conn.fetch(
        f"SELECT {', '.join(_COLUMNS)} FROM agent_events ORDER BY ts DESC LIMIT $1",
        limit,
    )


async def events_for_review(
    conn: asyncpg.Connection, review_id: int
) -> list[asyncpg.Record]:
    """One review's events in timestamp order (FR-30 trace page)."""
    return await conn.fetch(
        f"SELECT {', '.join(_COLUMNS)} FROM agent_events"
        " WHERE review_id = $1 ORDER BY ts",
        review_id,
    )


async def today_spend(conn: asyncpg.Connection) -> float:
    """Cost in USD since 00:00 UTC, summed from the ledger (FR-22)."""
    total = await conn.fetchval(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM agent_events"
        " WHERE ts >= date_trunc('day', now(), 'UTC')"
    )
    return float(total)


def _cell(record: asyncpg.Record, name: str) -> str:
    value = record[name]
    if value is None:
        return "-"
    if name == "ts":
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    if name == "cost_usd":
        return f"{value:.6f}"
    return str(value)


def format_events(records: Sequence[asyncpg.Record]) -> str:
    """Plain table, all columns shown; no terminal-width truncation to hide redaction."""
    rows = [[_cell(record, name) for name in _COLUMNS] for record in records]
    widths = [
        max(len(name), *(len(row[index]) for row in rows))
        for index, name in enumerate(_COLUMNS)
    ]
    lines = [
        "  ".join(name.ljust(width) for name, width in zip(_COLUMNS, widths)).rstrip()
    ]
    lines.extend(
        "  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip()
        for row in rows
    )
    return "\n".join(lines)


async def demo(conn: asyncpg.Connection) -> None:
    """One event with every field set; the outcome holds credentials to be redacted."""
    await record_event(
        conn,
        project="demo/project",
        agent="demo-agent",
        type="demo.error",
        model="openai:gpt-4o-mini",
        tokens_in=128,
        tokens_out=64,
        cost_usd=0.00042,
        latency_ms=1234,
        outcome=(
            "error: 401 from provider"
            " (Authorization: Bearer sk-demo-bearer-123456,"
            " api_key=sk-demo-key-987654)"
        ),
    )


async def _run(args: argparse.Namespace, settings: Settings) -> None:
    conn = await connect(settings)
    try:
        # A fresh database works without a separate `python -m app.db` first.
        await apply_schema(conn, settings.embedding_dimensions)
        if args.command == "demo":
            await demo(conn)
            print("demo event inserted (outcome redacted)")
        else:
            print(format_events(await tail(conn, args.limit)))
    finally:
        await conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.events", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="insert one event with every field set")
    tail_command = commands.add_parser("tail", help="print the latest events")
    tail_command.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    try:
        asyncio.run(_run(args, load_settings()))
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    except (OSError, asyncpg.PostgresError) as exc:
        print(f"database error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
