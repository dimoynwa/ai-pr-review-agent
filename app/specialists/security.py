"""The security specialist (FR-10, FR-11, NFR-5).

:func:`security_node` is the review-graph node: it runs the prompt in
``app/prompts/security.md`` through :func:`~app.specialists.runner.run_specialist`
and writes the findings (``agent_type="security"``) into ``ReviewState``. When
the specialist fails, the node records ``security`` in ``failed_agents``
instead of raising, so the review goes on as partial (FR-11). A stopped budget
still raises: it stops the whole review.

The prompt file starts with ``<!-- version: N -->``; ``security@N`` is stored
on every ``llm.call`` event. Bump it whenever the prompt changes.

Manual check (needs ``docker compose up -d db redis`` and a chat model)::

    uv run python -m app.specialists.security eval/golden/security-sql-injection.diff
    uv run python -m app.specialists.security eval/golden/security-hardcoded-secret.diff \\
        [--context FILE]

Each prints a findings table (severity, category, file:lines, summary,
confidence); the planted issue is in it. ``FILE`` is a review context as JSON
(``ReviewContext.to_json()``, as ``python -m app.context ... --json`` prints it).
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.budget import BudgetExceeded
from app.events import redact
from app.findings import Finding
from app.models import Models
from app.review_context import ReviewContext
from app.specialists.runner import run_specialist
from app.state import ReviewState

AGENT = "security"
PROMPT_FILE = Path(__file__).resolve().parent.parent / "prompts" / f"{AGENT}.md"
_VERSION = re.compile(r"\A<!--\s*version:\s*(\d+)\s*-->\n")


def load_prompt(path: Path = PROMPT_FILE) -> tuple[str, str]:
    """The prompt text without its version line, and its version (``security@N``)."""
    text = path.read_text()
    match = _VERSION.match(text)
    if not match:
        raise ValueError(f"{path} must start with '<!-- version: N -->'")
    return text[match.end():], f"{path.stem}@{match.group(1)}"


async def security_node(state: ReviewState, models: Models, **run: Any) -> dict[str, Any]:
    """Findings of the security specialist, or ``security`` as a failed agent.

    ``run`` goes to ``run_specialist`` (timeout, retries, backoff).
    """
    try:
        prompt, version = load_prompt()
        found = await run_specialist(
            models, AGENT, prompt, version, state["diff"],
            state.get("context") or ReviewContext(items=[], source="none"),
            project=str(state["project_id"]), review_id=state.get("review_id"), **run)
    except BudgetExceeded:
        raise
    except Exception:  # failure, timeout, invalid output: the review goes on (FR-11)
        return {"failed_agents": [AGENT]}
    return {"findings": [finding.model_dump() for finding in found]}


def table(findings: list[Finding] | list[dict[str, Any]]) -> str:
    """Findings as a plain-text table for the CLI."""
    rows = [dict(f) if isinstance(f, dict) else f.model_dump() for f in findings]
    if not rows:
        return "no findings"
    lines = [f"{'SEVERITY':<9} {'CATEGORY':<23} {'LOCATION':<60} {'CONF':>4}  SUMMARY"]
    for r in rows:
        where = f"{r['file_path']}:{r['line_start']}-{r['line_end']}"
        lines.append(f"{r['severity']:<9} {r['category']:<23} {where:<60} "
                     f"{r['confidence']:>4.2f}  {r['summary']}")
    return "\n".join(lines)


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
        out = await security_node(state, Models(settings, conn))
    finally:
        await conn.close()
    if out.get("failed_agents"):
        print("specialist failure: security (see the llm.call events)")
        return 1
    print(table(out["findings"]))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.specialists.security", description=__doc__.splitlines()[0]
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
