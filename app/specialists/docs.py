"""The docs specialist (FR-10, FR-11, NFR-5).

:func:`docs_node` is the review-graph node: it runs the prompt in
``app/prompts/docs.md`` through :func:`~app.specialists.runner.run_specialist`
and writes the findings (``agent_type="docs"``) into ``ReviewState``. When the
specialist fails, the node records ``docs`` in ``failed_agents`` instead of
raising, so the review goes on as partial (FR-11). A stopped budget still
raises: it stops the whole review.

The prompt file starts with ``<!-- version: N -->``; ``docs@N`` is stored on
every ``llm.call`` event. Bump it whenever the prompt changes.

Manual check (needs ``docker compose up -d db redis`` and a chat model)::

    uv run python -m app.specialists.docs eval/golden/docs-outdated-doc.diff [--context FILE]

It prints a findings table (severity, category, file:lines, summary,
confidence); the stale "every order earns points" claim is in it. ``FILE`` is a
review context as JSON (``ReviewContext.to_json()``, as ``python -m app.context
... --json`` prints it).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.budget import BudgetExceeded
from app.events import redact
from app.models import Models
from app.review_context import ReviewContext
from app.specialists.runner import run_specialist
from app.specialists.security import load_prompt, table
from app.state import ReviewState

AGENT = "docs"
PROMPT_FILE = Path(__file__).resolve().parent.parent / "prompts" / f"{AGENT}.md"


async def docs_node(state: ReviewState, models: Models, **run: Any) -> dict[str, Any]:
    """Findings of the docs specialist, or ``docs`` as a failed agent.

    ``run`` goes to ``run_specialist`` (timeout, retries, backoff).
    """
    try:
        prompt, version = load_prompt(PROMPT_FILE)
        found = await run_specialist(
            models, AGENT, prompt, version, state["diff"],
            state.get("context") or ReviewContext(items=[], source="none"),
            project=str(state["project_id"]), review_id=state.get("review_id"), **run)
    except BudgetExceeded:
        raise
    except Exception:  # failure, timeout, invalid output: the review goes on (FR-11)
        return {"failed_agents": [AGENT]}
    return {"findings": [finding.model_dump() for finding in found]}


async def _run(args: argparse.Namespace) -> int:
    from app.config import load_settings
    from app.db import apply_schema, connect

    settings = load_settings()
    context = (ReviewContext.from_json(Path(args.context).read_text()) if args.context
               else ReviewContext(items=[], source="none"))
    conn = await connect(settings)
    try:
        await apply_schema(conn, settings.embedding_dimensions)
        state: ReviewState = {"project_id": 0, "diff": Path(args.diff).read_text(),
                              "context": context}
        out = await docs_node(state, Models(settings, conn))
    finally:
        await conn.close()
    if out.get("failed_agents"):
        print("specialist failure: docs (see the llm.call events)")
        return 1
    print(table(out["findings"]))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.specialists.docs", description=__doc__.splitlines()[0]
    )
    parser.add_argument("diff", help="a unified diff file")
    parser.add_argument("--context", help="review context JSON (ReviewContext.to_json())")
    try:
        return asyncio.run(_run(parser.parse_args(argv)))
    except Exception as exc:  # config, database or provider errors: one line, not a traceback
        print(f"error: {redact(str(exc))}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
