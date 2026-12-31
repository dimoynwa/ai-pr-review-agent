"""Contract for the docs specialist node (FR-10, FR-11, NFR-5).

Needs ``docker compose up -d --wait db redis``: the node calls through
``Models``, which checks the budget and records ``llm.call`` in Postgres.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import asyncpg
import pytest

import app.config
from app.budget import BudgetExceeded
from app.db import apply_schema
from app.findings import Category
from app.models import Models
from app.review_context import sample
from app.specialists import docs as docs_specialist
from app.specialists.docs import PROMPT_FILE, docs_node, main
from app.specialists.security import load_prompt
from tests.conftest import REQUIRED_SETTINGS
from tests.test_specialist_runner import ScriptedModel, db_url  # noqa: F401 - fixture

GOLDEN = Path(__file__).resolve().parent.parent / "eval" / "golden"
STALE_CLAIM = {
    "severity": "MEDIUM", "category": "outdated-doc",
    "summary": "the doc comment promises points for every order, but the new guard pays none",
    "file_path": "src/main/java/com/acme/orders/LoyaltyPoints.java",
    "line_start": 10, "line_end": 11,
    "suggestion": "state the floor: an order below MIN_EARNING_SUBTOTAL earns no points",
    "confidence": 0.9,
    "rationale": "the comment still says every order earns points whatever its subtotal, "
                 "while the added guard returns 0 below MIN_EARNING_SUBTOTAL"}


async def _node(db_url: str, model: Any, diff: str):  # noqa: F811
    """Run the node against ``model``; return its state update and the llm.call events."""
    conn = await asyncpg.connect(db_url)
    try:
        await apply_schema(conn, 256)
        models = Models(app.config.Settings(_env_file=None, **REQUIRED_SETTINGS), conn,
                        chat_model=model)
        state = {"review_id": None, "project_id": 1187, "diff": diff, "context": sample()}
        update = await docs_node(state, models, backoff=0)
        events = await conn.fetch("SELECT agent, project, outcome, detail FROM agent_events")
        return update, events
    finally:
        await conn.close()


def test_prompt_is_versioned_and_covers_categories_and_context() -> None:
    prompt, version = load_prompt(PROMPT_FILE)
    assert version == "docs@1" and not prompt.startswith("<!--")
    for category in ("missing-doc", "outdated-doc"):
        assert f"- {category}:" in prompt and category in Category.__args__
    for section in ("caller", "endpoint", "io", "covering test", "surviving base callers",
                    "may be framework-invoked"):
        assert section in prompt


def test_finding_goes_into_state_with_agent_type_and_prompt_version(db_url: str) -> None:  # noqa: F811
    model = ScriptedModel([STALE_CLAIM])
    diff = (GOLDEN / "docs-outdated-doc.diff").read_text()
    update, events = asyncio.run(_node(db_url, model, diff))
    assert list(update) == ["findings"]
    [finding] = update["findings"]
    assert (finding["agent_type"], finding["category"], finding["agreed_agents"]) == (
        "docs", "outdated-doc", [])
    assert [(e["agent"], e["project"], e["outcome"], json.loads(e["detail"])) for e in events] == [
        ("docs", "1187", "ok", {"prompt_version": "docs@1"})]
    system, user = model.calls[0]
    assert "docs reviewer" in system.content and "pointsFor" not in system.content
    assert "MIN_EARNING_SUBTOTAL" in user.content  # the planted change reaches the model


def test_failure_is_recorded_in_state_and_does_not_raise(db_url: str) -> None:  # noqa: F811
    model = ScriptedModel(ConnectionError("provider down"))
    update, events = asyncio.run(_node(db_url, model, "+ code"))
    assert update == {"failed_agents": ["docs"]}
    assert len(model.calls) == 4  # the first attempt and 3 retries
    assert [e["outcome"] for e in events] == ["error: provider down"] * 4


def test_stopped_budget_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stopped(*args: Any, **kwargs: Any) -> None:
        raise BudgetExceeded(5.0, 5.0)

    monkeypatch.setattr(docs_specialist, "run_specialist", stopped)
    with pytest.raises(BudgetExceeded):
        asyncio.run(docs_node({"project_id": 1, "diff": ""}, models=None))  # type: ignore[arg-type]


def test_cli_prints_a_findings_table(db_url: str, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
                                     capsys, tmp_path) -> None:
    settings = app.config.Settings(_env_file=None, **(REQUIRED_SETTINGS | {"database_url": db_url}))
    monkeypatch.setattr(app.config, "load_settings", lambda: settings)
    monkeypatch.setattr(docs_specialist, "Models",
                        lambda s, c: Models(s, c, chat_model=ScriptedModel([STALE_CLAIM])))
    context = tmp_path / "context.json"
    context.write_text(sample().to_json())
    assert main([str(GOLDEN / "docs-outdated-doc.diff"), "--context", str(context)]) == 0
    header, row = capsys.readouterr().out.strip().splitlines()
    assert header.split()[:4] == ["SEVERITY", "CATEGORY", "LOCATION", "CONF"]
    assert row.split()[:4] == ["MEDIUM", "outdated-doc",
                               "src/main/java/com/acme/orders/LoyaltyPoints.java:10-11", "0.90"]
