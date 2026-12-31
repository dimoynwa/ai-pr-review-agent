"""Contract for the review gates (FR-8, FR-13, FR-14, FR-22, FR-28, AC-7, AC-9, AC-10, AC-14, AC-20).

Needs ``docker compose up -d --wait db redis``. The fake GitLab serves one MR of
the fixture project (tests/test_graph.py) and records the notes posted on it.
No network.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import asyncpg
import httpx

import app.graph
from app.checkpoint import checkpointer
from app.db import apply_schema
from app.gitlab import GitLab
from app.graph import BUDGET_NOTE, check_gates, hitl_state, review_graph, run_review
from app.models import Models
from app.reviews import create_review
from tests.test_codegraph import HEAD, PROJECT, pack
from tests.test_graph import ANSWERS, IID, MR, AgentModel, FakeGitLab, finding
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture

NEW_HEAD = "c" * 40


class NotingGitLab(FakeGitLab):
    """The fixture MR at ``head``; notes posted on it are kept."""

    def __init__(self, head: str = HEAD) -> None:
        super().__init__()
        self.archives[NEW_HEAD] = pack("head", NEW_HEAD)
        self.mr = {**MR, "diff_refs": {**MR["diff_refs"], "head_sha": head}}
        self.notes: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        mr_path = f"/api/v4/projects/{PROJECT}/merge_requests/{IID}"
        if request.method == "POST" and request.url.path == f"{mr_path}/notes":
            self.notes.append(json.loads(request.content)["body"])
            return httpx.Response(201, json={"id": len(self.notes)})
        if request.url.path == mr_path:
            return httpx.Response(200, json=self.mr)
        return super().__call__(request)


async def _review(url: str, settings, model: AgentModel, gitlab: NotingGitLab | None = None,
                  row_head: str | None = None, **overrides: Any) -> dict[str, Any]:
    """Run one review; ``row_head`` is the head the review row is for, when it is
    not the MR's current head (a job queued before a newer commit)."""
    settings = settings.model_copy(update={"grode_timeout_seconds": 120} | overrides)
    fake = gitlab or NotingGitLab()
    async with asyncpg.create_pool(url, min_size=1, max_size=8) as pool, checkpointer(url) as saver:
        async with pool.acquire() as conn:
            await apply_schema(conn, 256)
        async with GitLab(settings, pool, backoff=0, transport=httpx.MockTransport(fake)) as client:
            row_mr = {**fake.mr, "diff_refs": {**fake.mr["diff_refs"], "head_sha": row_head}} if row_head else fake.mr
            review_id = await create_review(pool, PROJECT, row_mr, IID)
            graph = review_graph(saver, pool, client, Models(settings, pool, chat_model=model),
                                 settings, backoff=0)
            ran: list[str] = []
            state = await run_review(graph, pool, review_id, PROJECT, IID, on_node=ran.append)
        events = await pool.fetch("SELECT event_type, detail FROM agent_events WHERE review_id = $1",
                                  review_id)
        reviews = await pool.fetch("SELECT id, head_sha, state FROM reviews ORDER BY id")
        review = await pool.fetchrow("SELECT * FROM reviews WHERE id = $1", review_id)
    kinds = [e["event_type"] for e in events]
    return {"state": state, "ran": ran, "review": review, "reviews": reviews, "notes": fake.notes,
            "downloads": fake.downloads, "kinds": kinds,
            "archive_calls": sum("archive" in (e["detail"] or "") for e in events)}


def _assert_stopped_before_any_work(out: dict[str, Any]) -> None:
    assert out["kinds"].count("llm.call") == 0
    assert out["downloads"] == [] and out["archive_calls"] == 0  # no archive downloaded
    assert not [k for k in out["kinds"] if k.startswith("grode.")]  # no Grode run
    assert out["review"]["context"] is None
    assert out["ran"] == ["fetch_mr", "gates", "status_note"]
    assert len(out["notes"]) == 1  # one status note, no findings (FR-28)


def test_too_large_mr_is_skipped_with_one_note(db_url: str, settings) -> None:  # noqa: F811
    model = AgentModel(ANSWERS)
    out = asyncio.run(_review(db_url, settings, model, max_diff_lines=5))
    assert out["review"]["state"] == "skipped_too_large"
    _assert_stopped_before_any_work(out)
    assert "more than the 5 reviewed automatically (MAX_DIFF_LINES)" in out["notes"][0]
    assert model.calls == []


def test_spent_budget_stops_the_review_with_one_note(db_url: str, settings) -> None:  # noqa: F811
    model = AgentModel(ANSWERS)
    out = asyncio.run(_review(db_url, settings, model, daily_budget_usd=0))
    assert out["review"]["state"] == "budget_exceeded" and out["state"]["status"] == "budget_exceeded"
    _assert_stopped_before_any_work(out)
    assert out["notes"] == [BUDGET_NOTE]


def test_budget_stopped_by_a_specialist_ends_the_review_once(db_url: str, settings,  # noqa: F811
                                                             monkeypatch) -> None:
    async def gate_passes(*args: Any) -> float:
        return 0.0

    monkeypatch.setattr(app.graph, "require_budget", gate_passes)  # spent after the gate
    model = AgentModel(ANSWERS)
    out = asyncio.run(_review(db_url, settings, model, daily_budget_usd=0))
    assert out["review"]["state"] == "budget_exceeded"
    assert model.calls == [] and out["kinds"].count("llm.call") == 0  # every guard blocked
    assert out["notes"] == [BUDGET_NOTE]  # four blocked specialists, one note
    assert out["ran"][-2:] == ["aggregate", "status_note"]  # the graph itself ended the review

    # Run again once budget is available: the finished review is not resumed,
    # no specialist runs, no second note, and budget_exceeded is not replaced.
    again = AgentModel(ANSWERS)
    out = asyncio.run(_review(db_url, settings, again))
    assert out["ran"] == [] and again.calls == [] and out["notes"] == []
    assert out["review"]["state"] == "budget_exceeded"


def test_hitl_state(settings) -> None:
    auto = settings.model_copy(update={"auto_publish": True})
    clean = [finding("logic-error", 0.9)]
    critical = [{**clean[0], "severity": "CRITICAL"}]
    assert hitl_state(False, clean, 0.9, auto) == "approved"
    assert hitl_state(False, [], 1.0, auto) == "approved"
    assert hitl_state(True, clean, 0.9, auto) == "pending_approval"  # partial (AC-6)
    assert hitl_state(False, critical, 0.9, auto) == "pending_approval"  # CRITICAL (AC-7)
    assert hitl_state(False, clean, 0.69, auto) == "pending_approval"  # below the threshold
    assert hitl_state(False, clean, 0.9, settings) == "pending_approval"  # AUTO_PUBLISH=false


def test_check_gates_on_the_line_limit(db_url: str, settings) -> None:  # noqa: F811
    diff = "--- a/A.java\n+++ b/A.java\n@@ -1,2 +1,2 @@\n-a\n+b\n c\n"

    async def gate(limit: int) -> str | None:
        async with asyncpg.create_pool(db_url, min_size=1, max_size=2) as pool:
            async with pool.acquire() as conn:
                await apply_schema(conn, 256)
            return await check_gates(diff, pool, settings.model_copy(update={"max_diff_lines": limit}))

    assert asyncio.run(gate(2)) is None  # 1 added + 1 removed = the limit: reviewed
    assert asyncio.run(gate(1)) == "skipped_too_large"


def test_auto_publish_approves_only_a_clean_review(db_url: str, settings) -> None:  # noqa: F811
    out = asyncio.run(_review(db_url, settings, AgentModel(ANSWERS), auto_publish=True))
    assert out["review"]["state"] == "approved" and out["notes"] == []

    critical = ANSWERS | {"security": [{**finding("injection", 0.9, line=40), "severity": "CRITICAL"}]}
    gitlab = NotingGitLab(head=NEW_HEAD)
    out = asyncio.run(_review(db_url, settings, AgentModel(critical), gitlab, auto_publish=True))
    assert out["review"]["state"] == "pending_approval"


def test_new_head_supersedes_older_unpublished_reviews(db_url: str, settings) -> None:  # noqa: F811
    first = asyncio.run(_review(db_url, settings, AgentModel(ANSWERS)))
    assert first["review"]["state"] == "pending_approval"

    second = asyncio.run(_review(db_url, settings, AgentModel(ANSWERS), NotingGitLab(head=NEW_HEAD)))
    states = {r["head_sha"]: r["state"] for r in second["reviews"]}
    assert states == {HEAD: "superseded", NEW_HEAD: "pending_approval"}


def test_a_published_review_is_never_superseded(db_url: str, settings) -> None:  # noqa: F811
    asyncio.run(_review(db_url, settings, AgentModel(ANSWERS)))

    async def publish() -> None:
        conn = await asyncpg.connect(db_url)
        await conn.execute("UPDATE reviews SET state = 'published'")
        await conn.close()

    asyncio.run(publish())
    second = asyncio.run(_review(db_url, settings, AgentModel(ANSWERS), NotingGitLab(head=NEW_HEAD)))
    assert {r["head_sha"]: r["state"] for r in second["reviews"]} == {
        HEAD: "published", NEW_HEAD: "pending_approval"}


def _queue(url: str, head: str) -> None:
    """A review of ``head`` waiting in the queue, as the webhook leaves it."""
    async def insert() -> None:
        conn = await asyncpg.connect(url)
        try:
            await apply_schema(conn, 256)
            await create_review(conn, PROJECT, {**MR, "diff_refs": {**MR["diff_refs"], "head_sha": head}}, IID)
        finally:
            await conn.close()
    asyncio.run(insert())


def test_a_superseded_queued_review_that_starts_late_stays_superseded(db_url: str, settings) -> None:  # noqa: F811
    _queue(db_url, HEAD)  # the older head's job is still queued ...
    newer = asyncio.run(_review(db_url, settings, AgentModel(ANSWERS), NotingGitLab(head=NEW_HEAD)))
    assert {r["head_sha"]: r["state"] for r in newer["reviews"]} == {
        HEAD: "superseded", NEW_HEAD: "pending_approval"}  # ... when the newer head supersedes it

    late = AgentModel(ANSWERS)
    stale = asyncio.run(_review(db_url, settings, late, NotingGitLab(head=NEW_HEAD), row_head=HEAD))
    assert stale["ran"] == [] and late.calls == []  # superseded: not even started
    assert {r["head_sha"]: r["state"] for r in stale["reviews"]} == {
        HEAD: "superseded", NEW_HEAD: "pending_approval"}  # and the newer review is untouched


def test_a_review_of_a_head_the_mr_moved_past_supersedes_itself(db_url: str, settings) -> None:  # noqa: F811
    model = AgentModel(ANSWERS)
    out = asyncio.run(_review(db_url, settings, model, NotingGitLab(head=NEW_HEAD), row_head=HEAD))
    assert out["review"]["state"] == "superseded" and out["ran"] == ["fetch_mr"]
    assert model.calls == [] and out["downloads"] == []  # no diff of another head reviewed
