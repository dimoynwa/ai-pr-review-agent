"""Publish job contract (FR-13, FR-16, FR-28, FR-32, FR-38, AC-8, AC-14, AC-32, AC-40).

Needs ``docker compose up -d --wait db redis``. GitLab is a stateful
``httpx.MockTransport`` fake: it keeps the notes posted on one MR and can start
failing after a number of writes. No network, no LLM.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import asyncpg
import httpx
from pydantic import SecretStr

import app.worker
from app.db import apply_schema
from app.gitlab import GitLab
from app.graph import hitl_state, stop_review
from app.publish import changed_lines, publish_review
from tests.test_api_decisions import ALICE, BOB
from tests.test_api_decisions import run as run_api
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture
from tests.test_webhook import FakeQueue, make_settings

PROJECT, IID, FILE = 1, 1, "src/A.java"
DIFF = "@@ -1,3 +1,4 @@\n line one\n+    query(input);\n line three\n+    close();\n"


class FakeMR:
    """One MR: its state and head, its diff and the notes posted on it."""

    def __init__(self, head: str = "head-1", state: str = "opened", writes_before_failing: int | None = None):
        self.head, self.state, self.writes_before_failing = head, state, writes_before_failing
        self.notes: list[dict[str, Any]] = []
        self.calls = 0

    def refs(self) -> dict[str, str]:
        return {"base_sha": "base", "start_sha": "base", "head_sha": self.head}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        path, mr = request.url.path, f"/api/v4/projects/{PROJECT}/merge_requests/{IID}"
        if request.method == "POST":
            if self.writes_before_failing is not None:
                if self.writes_before_failing == 0:
                    return httpx.Response(500)
                self.writes_before_failing -= 1
            note = {"id": len(self.notes) + 100, **json.loads(request.content), "kind": path.rsplit("/", 1)[1]}
            self.notes.append(note)
            return httpx.Response(201, json=note)
        if path == mr:
            return httpx.Response(200, json={"iid": IID, "state": self.state, "sha": self.head,
                                             "diff_refs": self.refs()})
        if path == f"{mr}/diffs":
            return httpx.Response(200, json=[{"old_path": FILE, "new_path": FILE, "diff": DIFF}])
        if path == f"{mr}/notes":
            return httpx.Response(200, json=[{"id": n["id"], "body": n["body"]} for n in self.notes])
        return httpx.Response(404)

    def discussions(self) -> list[dict[str, Any]]:
        return [n for n in self.notes if n["kind"] == "discussions"]

    def summaries(self) -> list[dict[str, Any]]:
        return [n for n in self.notes if n["kind"] == "notes"]


FINDINGS = (("security", "HIGH", "injection", 2, 2, "query built from input"),
            ("quality", "MEDIUM", "logic-error", 3, 4, "close in the wrong place"),
            ("docs", "LOW", "outdated-doc", 10, 10, "stale comment"))


async def seed_review(conn: asyncpg.Connection, head: str = "head-1", chosen: slice | None = None) -> dict[str, Any]:
    """An ``approved`` review of ``head`` with the three findings; ``chosen`` picks
    the approved subset (recorded as the approval's finding_ids)."""
    review = await conn.fetchval(
        "INSERT INTO reviews (project_id, project_path, mr_iid, head_sha, state)"
        " VALUES ($1, 'acme/orders', $2, $3, 'approved') RETURNING id", PROJECT, IID, head)
    ids = [await conn.fetchval(
        "INSERT INTO findings (review_id, agent_type, severity, category, line_start, line_end, summary,"
        " file_path, confidence, rationale) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 0.9, 'why') RETURNING id",
        review, *f, FILE) for f in FINDINGS]
    await conn.execute("INSERT INTO hitl_decisions (review_id, username, decision, finding_ids)"
                       " VALUES ($1, 'alice', 'approve', $2)", review, ids[chosen] if chosen else None)
    return {"review": review, "findings": ids}


async def publish(url: str, fake: FakeMR, review_id: int, **settings: Any) -> dict[str, Any]:
    s = make_settings(**settings)
    async with asyncpg.create_pool(url, min_size=1, max_size=2) as pool:
        async with GitLab(s, pool, backoff=0, transport=httpx.MockTransport(fake)) as gitlab:
            state = await publish_review(pool, gitlab, s, review_id)
        return {"state": state,
                "review": await pool.fetchrow("SELECT * FROM reviews WHERE id = $1", review_id),
                "findings": await pool.fetch("SELECT * FROM findings WHERE review_id = $1 ORDER BY id", review_id),
                "errors": await pool.fetch("SELECT outcome FROM agent_events WHERE review_id = $1"
                                           " AND event_type = 'error'", review_id)}


def seeded(url: str, **kwargs: Any) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        conn = await asyncpg.connect(url)
        try:
            await apply_schema(conn, 256)
            return await seed_review(conn, **kwargs)
        finally:
            await conn.close()
    return asyncio.run(go())


def test_changed_lines_are_the_added_lines_of_the_new_file() -> None:
    assert changed_lines([{"new_path": FILE, "diff": DIFF}]) == {FILE: {2: "    query(input);", 4: "    close();"}}
    assert changed_lines([{"new_path": "gone", "deleted_file": True, "diff": "@@ -1 +0,0 @@\n-x\n"}]) == {}


def test_published_review_has_inline_findings_and_one_summary(db_url: str) -> None:  # noqa: F811
    """AC-8: inline discussions on the correct new lines; the unchanged-line finding
    in the summary, which starts with Changes requested (HIGH)."""
    ids, fake = seeded(db_url), FakeMR()
    out = asyncio.run(publish(db_url, fake, ids["review"]))
    assert out["state"] == out["review"]["state"] == "published"
    assert [(d["position"]["new_path"], d["position"]["new_line"], d["position"]["head_sha"])
            for d in fake.discussions()] == [(FILE, 2, "head-1"), (FILE, 4, "head-1")]
    assert "query built from input" in fake.discussions()[0]["body"]
    [summary] = fake.summaries()
    assert summary["body"].startswith("**Changes requested**")
    assert "By severity: HIGH 1, MEDIUM 1, LOW 1" in summary["body"]
    assert f"`{FILE}:10` **LOW** outdated-doc: stale comment" in summary["body"]
    assert out["review"]["summary_note_id"] == summary["id"]
    assert [bool(f["published_at"]) for f in out["findings"]] == [True, True, False]
    assert all(f["fingerprint"] for f in out["findings"][:2])


def test_only_the_approved_subset_is_published(db_url: str) -> None:  # noqa: F811
    ids, fake = seeded(db_url, chosen=slice(1, 3)), FakeMR()
    asyncio.run(publish(db_url, fake, ids["review"]))
    assert [d["position"]["new_line"] for d in fake.discussions()] == [4]
    [summary] = fake.summaries()
    assert not summary["body"].startswith("**Changes requested**") and "stale comment" in summary["body"]
    assert "query built from input" not in summary["body"]


def test_failed_publish_then_publish_again_posts_each_finding_and_the_summary_once(db_url: str) -> None:  # noqa: F811
    """AC-32: the first attempt posts one finding, then GitLab fails: publish_failed
    with the error in the events. After recovery, POST /publish and the job again."""
    ids, fake = seeded(db_url), FakeMR(writes_before_failing=1)
    failed = asyncio.run(publish(db_url, fake, ids["review"]))
    assert failed["review"]["state"] == "publish_failed" and len(fake.discussions()) == 1
    assert "500" in failed["errors"][0]["outcome"]

    fake.writes_before_failing = None
    queue = FakeQueue()

    async def body(client: httpx.AsyncClient, _: dict[str, Any], pool: asyncpg.Pool) -> list[int]:
        url = f"/reviews/{ids['review']}/publish"
        return [(await client.post(url, headers=BOB)).status_code, (await client.post(url, headers=ALICE)).status_code,
                (await client.post(url, headers=ALICE)).status_code]

    assert run_api(db_url, body, queue) == [403, 200, 409]  # approved now: not publish_failed
    assert queue.jobs == [("publish", {"review_id": ids["review"]})]
    again = asyncio.run(publish(db_url, fake, ids["review"]))
    assert again["review"]["state"] == "published"
    assert [d["position"]["new_line"] for d in fake.discussions()] == [2, 4]
    assert len(fake.summaries()) == 1


def test_summary_posted_before_a_failure_is_not_posted_again(db_url: str) -> None:  # noqa: F811
    ids, fake = seeded(db_url), FakeMR()
    asyncio.run(publish(db_url, fake, ids["review"]))
    asyncio.run(_set(db_url, "UPDATE reviews SET state = 'approved', summary_note_id = NULL WHERE id = $1",
                     ids["review"]))  # as if the job died right after posting
    out = asyncio.run(publish(db_url, fake, ids["review"]))
    assert (len(fake.discussions()), len(fake.summaries())) == (2, 1)
    assert out["review"]["summary_note_id"] == fake.summaries()[0]["id"]


def test_a_newer_heads_review_does_not_repost_a_published_finding(db_url: str) -> None:  # noqa: F811
    """AC-14: same file, category and line content on the new head: not posted again."""
    first, fake = seeded(db_url), FakeMR()
    asyncio.run(publish(db_url, fake, first["review"]))
    fake.head = "head-2"
    second = seeded(db_url, head="head-2")
    out = asyncio.run(publish(db_url, fake, second["review"]))
    assert out["state"] == "published"
    assert len(fake.discussions()) == 2 and len(fake.summaries()) == 2


def test_merged_mr_or_newer_head_supersedes_and_posts_nothing(db_url: str) -> None:  # noqa: F811
    ids = seeded(db_url)
    merged = FakeMR(state="merged")
    assert asyncio.run(publish(db_url, merged, ids["review"]))["state"] == "superseded"
    ids = seeded(db_url, head="head-old")
    moved = FakeMR(head="head-new")
    assert asyncio.run(publish(db_url, moved, ids["review"]))["state"] == "superseded"
    assert merged.notes == moved.notes == []


def test_publishing_disabled_posts_nothing_anywhere(db_url: str, settings) -> None:  # noqa: F811
    """AC-40: the job posts nothing, approve and publish-again return 409, a status
    note is not posted, and AUTO_PUBLISH does not approve."""
    ids, fake = seeded(db_url), FakeMR()
    out = asyncio.run(publish(db_url, fake, ids["review"], publish_enabled=False))
    assert (out["state"], fake.calls) == ("publish_failed", 0)
    assert "PUBLISH_ENABLED=false" in out["errors"][0]["outcome"]

    async def body(client: httpx.AsyncClient, seeded_ids: dict[str, Any], pool: asyncpg.Pool) -> list[int]:
        client._transport.app.state.settings = client._transport.app.state.settings.model_copy(
            update={"publish_enabled": False})
        return [(await client.post(f"/reviews/{seeded_ids['pending']}/approve", headers=ALICE)).status_code,
                (await client.post(f"/reviews/{ids['review']}/publish", headers=ALICE)).status_code,
                (await client.post(f"/reviews/{seeded_ids['pending']}/close", headers=ALICE)).status_code]

    assert run_api(db_url, body) == [409, 409, 200]

    async def stopped() -> str:
        async with asyncpg.create_pool(db_url, min_size=1, max_size=2) as pool:
            review = await pool.fetchval("INSERT INTO reviews (project_id, project_path, mr_iid, head_sha, state)"
                                         " VALUES (9, 'x/y', 1, 's', 'running') RETURNING id")
            await stop_review(pool, None, {"project_id": 9, "mr_iid": 1, "review_id": review, "diff": ""},  # type: ignore[arg-type]
                              "budget_exceeded", settings.model_copy(update={"publish_enabled": False}))
            return await pool.fetchval("SELECT state FROM reviews WHERE id = $1", review)

    assert asyncio.run(stopped()) == "budget_exceeded"  # gitlab=None: any post would raise
    auto = settings.model_copy(update={"auto_publish": True, "publish_enabled": False})
    assert hitl_state(False, [], 0.9, auto) == "pending_approval"


def test_auto_approved_review_enqueues_the_publish_job(db_url: str, monkeypatch) -> None:  # noqa: F811
    async def approved(*args: Any) -> dict[str, str]:
        return {"status": "approved"}

    monkeypatch.setattr(app.worker, "run_review", approved)
    queue = FakeQueue()

    async def go() -> str:
        async with asyncpg.create_pool(db_url, min_size=1, max_size=2) as pool:
            async with pool.acquire() as conn:
                await apply_schema(conn, 256)
            ctx = {"pool": pool, "redis": queue, "graph": None,
                   "settings": make_settings(database_url=SecretStr(db_url))}
            return await app.worker.review(ctx, PROJECT, "acme/orders", IID, "head-1")

    assert asyncio.run(go()) == "approved"
    assert [job for job, _ in queue.jobs] == ["publish"]


async def _set(url: str, query: str, *args: Any) -> None:
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(query, *args)
    finally:
        await conn.close()
