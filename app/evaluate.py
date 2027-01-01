"""Evaluation over the golden diffs (FR-26, AC-15).

Each diff in ``eval/golden/`` plants exactly one issue; ``expected.json`` names
the specialist that should find it, the file and the line range (new side).
For every diff the four specialists run in parallel and :func:`~app.aggregate.aggregate`
filters and deduplicates their findings, as the review graph does between
``build_context`` and ``hitl_gate``. A planted issue is detected when a kept
finding is by the expected agent (or names it in ``agreed_agents`` after a
merge), is in the same file and overlaps the line range.

The golden diffs are standalone (no repository to build a Grode graph from),
so the specialists get diff-only context, and no review is stored: only the
``llm.call`` events, which count against the daily budget.

Manual check (needs ``docker compose up -d db`` and a real chat model; AC-15
passes at 4/5 or better, and the exit code is 1 below it)::

    uv run python -m app.evaluate
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import asyncpg

from app.aggregate import aggregate
from app.config import Settings
from app.graph import SPECIALISTS
from app.models import Models
from app.review_context import ReviewContext

GOLDEN = Path(__file__).resolve().parent.parent / "eval" / "golden"
PASS = 4  # AC-15: at least 4 of the 5 planted issues


def load_expected(golden: Path = GOLDEN) -> dict[str, dict[str, Any]]:
    return json.loads((golden / "expected.json").read_text())


def match(expected: dict[str, Any], kept: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The first kept finding that detects the planted issue, or ``None``."""
    return next((f for f in kept
                 if expected["agent"] in (f["agent_type"], *(f.get("agreed_agents") or []))
                 and f["file_path"] == expected["file_path"]
                 and f["line_start"] <= expected["line_end"] and expected["line_start"] <= f["line_end"]),
                None)


async def review_diff(models: Models, settings: Settings, diff: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Kept findings and failed agents of the four specialists on ``diff``."""
    state = {"project_id": 0, "review_id": None, "diff": diff,
             "context": ReviewContext(items=[], source="none (golden diff)")}
    updates = await asyncio.gather(*(node(state, models) for node in SPECIALISTS.values()))
    findings = [f for u in updates for f in u.get("findings", [])]
    failed = [a for u in updates for a in u.get("failed_agents", [])]
    return aggregate(diff, findings, settings.min_finding_confidence).kept, failed


async def evaluate(models: Models, settings: Settings, golden: Path = GOLDEN) -> list[dict[str, Any]]:
    """One row per golden diff: what was expected, the matching finding, failed agents."""
    rows = []
    for name, expected in load_expected(golden).items():
        kept, failed = await review_diff(models, settings, (golden / name).read_text())
        rows.append({"diff": name, **expected, "found": match(expected, kept), "failed": failed})
    return rows


def report(rows: list[dict[str, Any]]) -> str:
    lines = [f"{'DIFF':<32} {'AGENT':<9} {'DETECTED':<9} LOCATION"]
    for r in rows:
        f = r["found"]
        where = (f"{f['file_path']}:{f['line_start']}-{f['line_end']}" if f
                 else f"{r['file_path']}:{r['line_start']}-{r['line_end']} (expected)")
        failed = f"  failed: {', '.join(r['failed'])}" if r["failed"] else ""
        lines.append(f"{r['diff']:<32} {r['agent']:<9} {'yes' if f else 'no':<9} {where}{failed}")
    lines.append(f"{sum(r['found'] is not None for r in rows)}/{len(rows)} planted issues detected")
    return "\n".join(lines)


async def _run() -> int:
    from app.config import load_settings
    from app.db import apply_schema

    settings = load_settings()
    async with asyncpg.create_pool(settings.database_url.get_secret_value(), min_size=1, max_size=8) as pool:
        async with pool.acquire() as conn:
            await apply_schema(conn, settings.embedding_dimensions)
        print(f"model: {settings.chat_model}", flush=True)
        rows = await evaluate(Models(settings, pool), settings)
    print(report(rows))
    return 0 if sum(r["found"] is not None for r in rows) >= PASS else 1


def main() -> int:
    return asyncio.run(_run())


if __name__ == "__main__":
    sys.exit(main())
