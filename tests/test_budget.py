"""Budget guard contract (FR-22).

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

from app.budget import BudgetExceeded, main, require_budget
from app.db import apply_schema
from app.events import record_event
from tests.conftest import REQUIRED_SETTINGS

ADMIN_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost:55432/postgres"
)
TEST_DB = "ai_pr_review_test_budget"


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


async def _add_spend(conn: asyncpg.Connection, amount: float) -> None:
    await record_event(conn, project="group/project", type="llm.call", cost_usd=amount)


@pytest.mark.asyncio
async def test_below_budget_allows_and_returns_todays_spend(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        assert await require_budget(conn, 10) == 0
        await _add_spend(conn, 0.75)
        assert await require_budget(conn, 10) == pytest.approx(0.75)
        # One call may overshoot by its own cost: 9.999 is still under 10.
        await _add_spend(conn, 9.249)
        assert await require_budget(conn, 10) == pytest.approx(9.999)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_at_or_above_budget_blocks(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        await _add_spend(conn, 10)  # exactly the budget is already too much
        with pytest.raises(BudgetExceeded) as error:
            await require_budget(conn, 10)
        assert error.value.spent == pytest.approx(10)
        assert error.value.budget == 10
        await _add_spend(conn, 0.01)
        with pytest.raises(BudgetExceeded):
            await require_budget(conn, 10)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_zero_budget_blocks_before_any_spend(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        with pytest.raises(BudgetExceeded) as error:
            await require_budget(conn, 0)
        assert error.value.spent == 0
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_yesterday_spend_is_ignored(db_url: str) -> None:
    conn = await _connect(db_url)
    try:
        await conn.execute(
            "INSERT INTO agent_events (ts, project, event_type, cost_usd)"
            " VALUES (date_trunc('day', now(), 'UTC') - interval '1 second',"
            " 'group/project', 'llm.call', 100)",
        )
        assert await require_budget(conn, 10) == 0
    finally:
        await conn.close()


def test_manual_check_allows_then_blocks(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in {**REQUIRED_SETTINGS, "database_url": db_url}.items():
        monkeypatch.setenv(name.upper(), value)
    assert main() == 0
    out = capsys.readouterr().out
    assert "today $0.0000 / $10.00 - allowed" in out
    monkeypatch.setenv("DAILY_BUDGET_USD", "0")
    assert main() == 0
    out = capsys.readouterr().out
    assert "today $0.0000 / $0.00 - blocked" in out
    assert "postgres:postgres" not in out  # the connection secret is never printed
