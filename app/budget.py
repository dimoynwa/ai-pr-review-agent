"""Daily spend guard: one check before every LLM or embedding call (FR-22).

"Today" is the UTC day and spend is summed from ``agent_events`` by
:func:`app.events.today_spend`. The check reads the ledger but reserves nothing,
so one call may overshoot the budget by its own cost — that is the contract.

Manual check::

    uv run python -m app.budget                      # today $X / $10.00 - allowed
    DAILY_BUDGET_USD=0 uv run python -m app.budget   # today $X / $0.00 - blocked
"""

from __future__ import annotations

import asyncio
import sys

import asyncpg

from app.config import ConfigError, Settings, load_settings
from app.db import apply_schema, connect
from app.events import today_spend


class BudgetExceeded(RuntimeError):
    """Today's spend is at or above the configured daily budget."""

    def __init__(self, spent: float, budget: float) -> None:
        self.spent = spent
        self.budget = budget
        super().__init__(
            f"today's spend ${spent:.4f} is at or above DAILY_BUDGET_USD ${budget:.2f}"
        )


async def require_budget(
    conn: asyncpg.Connection, daily_budget_usd: float
) -> float:
    """Return today's spend below the budget; raise :class:`BudgetExceeded` at or above it.

    Call it immediately before a priced call. The cost is not reserved, so the
    call may overshoot the budget by its own cost (FR-22).
    """
    spent = await today_spend(conn)
    if spent >= daily_budget_usd:
        raise BudgetExceeded(spent, daily_budget_usd)
    return spent


async def _run(settings: Settings) -> None:
    conn = await connect(settings)
    try:
        # A fresh database works without a separate `python -m app.db` first.
        await apply_schema(conn, settings.embedding_dimensions)
        try:
            spent = await require_budget(conn, settings.daily_budget_usd)
        except BudgetExceeded as exc:
            print(f"today ${exc.spent:.4f} / ${exc.budget:.2f} - blocked")
            return
        print(f"today ${spent:.4f} / ${settings.daily_budget_usd:.2f} - allowed")
    finally:
        await conn.close()


def main() -> int:
    try:
        asyncio.run(_run(load_settings()))
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    except (OSError, asyncpg.PostgresError) as exc:
        print(f"database error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
