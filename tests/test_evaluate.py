"""Contract for the evaluation command (FR-26, AC-15), scored offline.

Needs ``docker compose up -d --wait db redis``: the specialists call through
``Models``, which records ``llm.call`` in Postgres. The chat model is a fake that
answers per specialist and per golden diff; the real-LLM run is manual.
"""

from __future__ import annotations

import asyncio
from typing import Any

import asyncpg
import pytest
from langchain_core.messages import AIMessage

import app.config
import app.evaluate
from app.db import apply_schema
from app.evaluate import GOLDEN, evaluate, load_expected, match, report
from app.models import Models
from tests.conftest import REQUIRED_SETTINGS
from tests.test_graph import ROLES
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture

EXPECTED = load_expected()
CATEGORY = {"security": "injection", "quality": "logic-error", "tests": "missing-test", "docs": "outdated-doc"}


def planted(name: str, agent: str | None = None, **extra: Any) -> dict[str, Any]:
    e = EXPECTED[name]
    return {"severity": "HIGH", "category": CATEGORY[agent or e["agent"]], "summary": "planted",
            "file_path": e["file_path"], "line_start": e["line_start"], "line_end": e["line_end"],
            "suggestion": "", "confidence": 0.9, "rationale": "fixture", **extra}


# Per (agent, diff): the expected specialist finds 4 of the 5 planted issues; docs
# points at the method instead of the stale doc line, and quality also reports the
# injection (merged into security's finding as an agreed agent).
ANSWERS = {
    ("security", "security-sql-injection.diff"): [planted("security-sql-injection.diff")],
    ("quality", "security-sql-injection.diff"): [planted("security-sql-injection.diff", "quality",
                                                         category="injection", confidence=0.7)],
    ("security", "security-hardcoded-secret.diff"): [planted("security-hardcoded-secret.diff",
                                                             line_start=19, line_end=19)],
    ("quality", "quality-off-by-one.diff"): [planted("quality-off-by-one.diff")],
    ("tests", "tests-missing-test.diff"): [planted("tests-missing-test.diff")],
    ("docs", "docs-outdated-doc.diff"): [planted("docs-outdated-doc.diff", line_start=14, line_end=20)],
}


class GoldenModel:
    """Fake chat model: answers by the reviewer the system prompt names and the diff sent."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def bind_tools(self, tools: Any, tool_choice: Any = None) -> GoldenModel:
        return self

    async def ainvoke(self, messages: Any, **kwargs: Any) -> AIMessage:
        agent = next(a for a, role in ROLES.items() if role in messages[0].content)
        diff = next(n for n in EXPECTED if EXPECTED[n]["file_path"] in messages[1].content)
        self.calls.append((agent, diff))
        return AIMessage(content="", tool_calls=[{"name": "Findings", "id": "call",
                                                  "args": {"findings": ANSWERS.get((agent, diff), [])}}],
                         usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110})


def settings_for(url: str) -> app.config.Settings:
    return app.config.Settings(_env_file=None, **(REQUIRED_SETTINGS | {"database_url": url}))


def test_expected_covers_each_golden_diff_once_with_one_agent_each() -> None:
    assert sorted(EXPECTED) == sorted(p.name for p in GOLDEN.glob("*.diff"))
    assert {e["agent"] for e in EXPECTED.values()} == set(CATEGORY)
    for name, e in EXPECTED.items():  # the planted range is on changed/shown lines of that file
        assert f"+++ b/{e['file_path']}" in (GOLDEN / name).read_text()


@pytest.mark.parametrize(("finding", "detected"), [
    ({}, True),
    ({"line_start": 22, "line_end": 30}, True),                              # overlaps the end
    ({"line_start": 23, "line_end": 30}, False),                             # just past it
    ({"agent_type": "quality"}, False),                                      # wrong agent
    ({"agent_type": "quality", "agreed_agents": ["security"]}, True),        # merged duplicate
    ({"file_path": "src/main/java/com/acme/orders/OrderController.java"}, False),
])
def test_match_needs_agent_file_and_overlapping_lines(finding: dict[str, Any], detected: bool) -> None:
    kept = [{**planted("security-sql-injection.diff"), "agent_type": "security", **finding}]
    assert (match(EXPECTED["security-sql-injection.diff"], kept) is not None) is detected


def test_fake_model_finding_four_of_five_scores_four_of_five(db_url: str) -> None:  # noqa: F811
    async def go() -> tuple[list[dict[str, Any]], GoldenModel]:
        model = GoldenModel()
        async with asyncpg.create_pool(db_url, min_size=1, max_size=8) as pool:
            async with pool.acquire() as conn:
                await apply_schema(conn, 256)
            settings = settings_for(db_url)
            return await evaluate(Models(settings, pool, chat_model=model), settings), model

    rows, model = asyncio.run(go())
    assert sorted(model.calls) == sorted((a, d) for a in ROLES for d in EXPECTED)  # 4 specialists x 5 diffs
    detected = {r["diff"]: r["found"] for r in rows}
    assert [d for d, f in detected.items() if f is None] == ["docs-outdated-doc.diff"]
    assert detected["security-sql-injection.diff"]["agreed_agents"] == ["quality"]
    assert (detected["security-hardcoded-secret.diff"]["line_start"], rows[0]["failed"]) == (19, [])
    text = report(rows)
    assert text.splitlines()[-1] == "4/5 planted issues detected"
    assert "docs-outdated-doc.diff           docs      no" in text


def test_cli_prints_the_table_and_fails_below_four(db_url: str, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
                                                    capsys) -> None:
    monkeypatch.setattr(app.config, "load_settings", lambda: settings_for(db_url))
    monkeypatch.setattr(app.evaluate, "Models", lambda s, p: Models(s, p, chat_model=GoldenModel()))
    assert app.evaluate.main() == 0
    out = capsys.readouterr().out.splitlines()
    assert out[1].split() == ["DIFF", "AGENT", "DETECTED", "LOCATION"] and len(out) == 8

    del ANSWERS[("quality", "quality-off-by-one.diff")]
    try:
        assert app.evaluate.main() == 1
        assert capsys.readouterr().out.splitlines()[-1] == "3/5 planted issues detected"
    finally:
        ANSWERS[("quality", "quality-off-by-one.diff")] = [planted("quality-off-by-one.diff")]
