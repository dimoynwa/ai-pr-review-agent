"""Decision API contract: approve, reject, close, retry, refresh
(FR-5, FR-13, FR-15, FR-20, FR-24, AC-8, AC-21, AC-38, AC-39).

Needs ``docker compose up -d --wait db redis``. GitLab is an ``httpx.MockTransport``:
``alice`` is Maintainer and ``bob`` Developer on projects 1 and 7; MR 2 is merged,
MR 3 has head ``sha-new``, every other MR is open. Redis is the in-memory ``FakeQueue``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
import httpx
from pydantic import SecretStr

import tests.test_graph
from app.api import create_app
from app.checkpoint import checkpointer
from app.db import apply_schema
from tests.test_graph import ANSWERS, AgentModel, FakeGitLab, _review
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture
from tests.test_webhook import FakeQueue, make_settings

USERS = {"glpat-alice-token": (1, "alice", 40), "glpat-bob-token": (2, "bob", 30)}
ALICE = {"Authorization": "Bearer glpat-alice-token"}
BOB = {"Authorization": "Bearer glpat-bob-token"}


def gitlab(request: httpx.Request) -> httpx.Response:
    path, by_name = request.url.path, {name: (uid, level) for uid, name, level in USERS.values()}
    if path == "/api/v4/user":
        user = USERS.get(request.headers.get("authorization", "").removeprefix("Bearer "))
        return httpx.Response(200, json={"id": user[0], "username": user[1]}) if user else httpx.Response(401)
    if path == "/api/v4/users":
        return httpx.Response(200, json=[{"id": by_name[request.url.params["username"]][0]}])
    parts = path.split("/")  # /api/v4/projects/<id>/...
    if parts[5:7] == ["members", "all"] and parts[4] in ("1", "7"):
        level = next(lvl for uid, lvl in by_name.values() if str(uid) == parts[7])
        return httpx.Response(200, json={"access_level": level})
    if parts[5:7] == ["repository", "compare"]:
        assert dict(request.url.params) == {"from": "base-1", "to": "sha-pending", "straight": "true"}
        return httpx.Response(200, json={"diffs": [{"old_path": "A.java", "new_path": "A.java", "diff": "@@ -1 +1 @@\n-a\n+b\n",
                                                    "new_file": False, "deleted_file": False, "renamed_file": False,
                                                    "a_mode": "100644"}]})
    if parts[5:6] == ["merge_requests"] and len(parts) == 7:
        mr = {"iid": int(parts[6]), "state": "merged" if parts[6] == "2" else "opened"}
        return httpx.Response(200, json=mr | ({"sha": "sha-new"} if parts[6] == "3" else {}))
    return httpx.Response(404)


async def seed(conn: asyncpg.Connection) -> dict[str, Any]:
    """``pending`` (MR 1, three findings), ``merged`` (MR 2), ``stale`` (MR 3, an older
    head), ``failed`` and ``published``."""
    ids: dict[str, Any] = {}
    for key, iid, state in (("pending", 1, "pending_approval"), ("merged", 2, "pending_approval"),
                            ("stale", 3, "pending_approval"), ("failed", 1, "failed"),
                            ("published", 1, "published")):
        ids[key] = await conn.fetchval(
            "INSERT INTO reviews (project_id, project_path, mr_iid, head_sha, state, error, started_at)"
            " VALUES (1, 'acme/orders', $1, $2, $3, $4, now() - interval '1 hour') RETURNING id",
            iid, f"sha-{key}", state, "boom" if state == "failed" else None)
    ids["findings"] = [await conn.fetchval(
        "INSERT INTO findings (review_id, agent_type, severity, category, summary, file_path,"
        " line_start, line_end, confidence, rationale) VALUES ($1, 'security', 'HIGH', 'injection', $2, 'A.java',"
        " $3, $3, 0.9, 'why') RETURNING id", ids["pending"], f"finding {n}", n) for n in range(3)]
    return ids


Body = Callable[[httpx.AsyncClient, dict[str, Any], asyncpg.Pool], Awaitable[Any]]


def run(url: str, body: Body, queue: FakeQueue | None = None) -> Any:
    """``body(client, ids, pool)`` against the app on a seeded database."""

    async def go() -> Any:
        async with asyncpg.create_pool(url, min_size=1, max_size=4) as pool:
            async with pool.acquire() as conn:
                await apply_schema(conn, 256)
                ids = await seed(conn)
            app = create_app(make_settings(database_url=SecretStr(url)), queue or FakeQueue(), pool,
                             transport=httpx.MockTransport(gitlab))
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://api") as client:
                return await body(client, ids, pool)

    return asyncio.run(go())


async def state_of(pool: asyncpg.Pool, review_id: int) -> str:
    return await pool.fetchval("SELECT state FROM reviews WHERE id = $1", review_id)


def test_maintainer_approves_a_subset_once_and_the_publish_job_is_enqueued(db_url: str) -> None:  # noqa: F811
    """AC-8: approved, decision with username and two finding ids, one publish job; again -> 409."""
    queue = FakeQueue()

    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> dict[str, Any]:
        chosen = ids["findings"][:2]
        url = f"/reviews/{ids['pending']}/approve"
        first = await client.post(url, json={"finding_ids": chosen[::-1]}, headers=ALICE)
        again = await client.post(url, json={"finding_ids": chosen}, headers=ALICE)
        return {"ids": ids, "chosen": chosen, "first": first, "again": again.status_code,
                "state": await state_of(pool, ids["pending"]),
                "decisions": await pool.fetch("SELECT * FROM hitl_decisions"),
                "events": await pool.fetch("SELECT outcome, detail FROM agent_events"
                                           " WHERE event_type = 'hitl.decision'")}

    got = run(db_url, body, queue)
    assert got["first"].status_code == 200
    assert got["first"].json() == {"id": got["ids"]["pending"], "state": "approved", "finding_ids": got["chosen"]}
    assert (got["again"], got["state"]) == (409, "approved")
    [decision] = got["decisions"]
    assert (decision["username"], decision["decision"], decision["finding_ids"], decision["reason"]) == (
        "alice", "approve", got["chosen"], None)
    assert decision["decided_at"] is not None
    assert queue.jobs == [("publish", {"review_id": got["ids"]["pending"]})]
    assert [e["outcome"] for e in got["events"]] == ["approve by alice"]


def test_approve_without_a_body_approves_every_finding(db_url: str) -> None:  # noqa: F811
    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        response = await client.post(f"/reviews/{ids['pending']}/approve", headers=ALICE)
        return response.status_code, await pool.fetchval("SELECT finding_ids FROM hitl_decisions")

    assert run(db_url, body) == (200, None)


def test_reject_stores_the_reason_and_enqueues_nothing(db_url: str) -> None:  # noqa: F811
    queue = FakeQueue()

    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        url = f"/reviews/{ids['pending']}/reject"
        codes = [(await client.post(url, json=b, headers=ALICE)).status_code
                 for b in ({}, {"reason": "   "}, {"reason": " false positives "})]
        row = await pool.fetchrow("SELECT username, decision, reason FROM hitl_decisions")
        return codes, dict(row), await state_of(pool, ids["pending"])

    assert run(db_url, body, queue) == (
        [422, 422, 200], {"username": "alice", "decision": "reject", "reason": "false positives"}, "rejected")
    assert queue.jobs == []


def test_developer_gets_403_and_nothing_changes(db_url: str) -> None:  # noqa: F811
    """AC-8: a Developer may read the review but not decide on it."""
    queue = FakeQueue()

    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        codes = [(await client.post(f"/reviews/{ids[key]}/{action}", json=payload, headers=BOB)).status_code
                 for key, action, payload in (("pending", "approve", None), ("pending", "reject", {"reason": "x"}),
                                              ("failed", "retry", None))]
        codes.append((await client.get(f"/reviews/{ids['pending']}", headers=BOB)).status_code)
        return codes, await pool.fetchval("SELECT count(*) FROM hitl_decisions"), [
            await state_of(pool, ids[k]) for k in ("pending", "failed")]

    assert run(db_url, body, queue) == ([403, 403, 403, 200], 0, ["pending_approval", "failed"])
    assert queue.jobs == []


def test_wrong_state_unknown_findings_and_missing_token(db_url: str) -> None:  # noqa: F811
    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> dict[str, int]:
        post = client.post
        return {
            "approve published": (await post(f"/reviews/{ids['published']}/approve", headers=ALICE)).status_code,
            "reject published": (await post(f"/reviews/{ids['published']}/reject", json={"reason": "x"},
                                            headers=ALICE)).status_code,
            "retry pending": (await post(f"/reviews/{ids['pending']}/retry", headers=ALICE)).status_code,
            "retry published": (await post(f"/reviews/{ids['published']}/retry", headers=ALICE)).status_code,
            "foreign finding": (await post(f"/reviews/{ids['pending']}/approve", json={"finding_ids": [999999]},
                                           headers=ALICE)).status_code,
            "empty subset": (await post(f"/reviews/{ids['pending']}/approve", json={"finding_ids": []},
                                        headers=ALICE)).status_code,
            "missing review": (await post("/reviews/999999/approve", headers=ALICE)).status_code,
            "no token": (await post(f"/reviews/{ids['pending']}/approve")).status_code,
            "decisions": await pool.fetchval("SELECT count(*) FROM hitl_decisions"),
        }

    assert run(db_url, body) == {
        "approve published": 409, "reject published": 409, "retry pending": 409, "retry published": 409,
        "foreign finding": 422, "empty subset": 422, "missing review": 404, "no token": 401, "decisions": 0}


def test_approving_a_review_of_a_merged_mr_supersedes_it(db_url: str) -> None:  # noqa: F811
    """FR-15: 409 and the review becomes superseded; no decision, no job."""
    queue = FakeQueue()

    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        response = await client.post(f"/reviews/{ids['merged']}/approve", headers=ALICE)
        return (response.status_code, response.json(), await state_of(pool, ids["merged"]),
                await pool.fetchval("SELECT count(*) FROM hitl_decisions"))

    assert run(db_url, body, queue) == (
        409, {"detail": {"message": "merge request is merged", "state": "superseded"}}, "superseded", 0)
    assert queue.jobs == []


def test_close_posts_nothing_and_records_who_closed(db_url: str) -> None:  # noqa: F811
    """AC-38: pending, failed and budget_exceeded reviews close; the reason is optional."""
    queue = FakeQueue()

    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        post = client.post
        codes = {
            "pending": (await post(f"/reviews/{ids['pending']}/close", headers=ALICE)).status_code,
            "failed": (await post(f"/reviews/{ids['failed']}/close", json={"reason": " not worth it "},
                                  headers=ALICE)).status_code,
            "again": (await post(f"/reviews/{ids['pending']}/close", headers=ALICE)).status_code,
            "published": (await post(f"/reviews/{ids['published']}/close", headers=ALICE)).status_code,
            "developer": (await post(f"/reviews/{ids['merged']}/close", headers=BOB)).status_code,
        }
        decisions = [tuple(r) for r in await pool.fetch(
            "SELECT review_id, username, decision, reason FROM hitl_decisions ORDER BY id")]
        states = [await state_of(pool, ids[k]) for k in ("pending", "failed", "merged")]
        return codes, decisions, states, ids

    codes, decisions, states, ids = run(db_url, body, queue)
    assert codes == {"pending": 200, "failed": 200, "again": 409, "published": 409, "developer": 403}
    assert decisions == [(ids["pending"], "alice", "close", None), (ids["failed"], "alice", "close", "not worth it")]
    assert states == ["closed", "closed", "pending_approval"]
    assert queue.jobs == []


def test_refresh_supersedes_reviews_of_merged_mrs_and_older_heads(db_url: str) -> None:  # noqa: F811
    """AC-39: Reporter access is enough; an open MR at the review's head, or a
    published review, stays as it is."""

    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        got = {k: (await client.post(f"/reviews/{ids[k]}/refresh", headers=BOB)).json()
               for k in ("merged", "stale", "pending", "published")}
        return got, await pool.fetchval("SELECT count(*) FROM hitl_decisions"), ids

    got, decisions, ids = run(db_url, body)
    assert got == {
        "merged": {"id": ids["merged"], "state": "superseded", "reason": "merge request is merged"},
        "stale": {"id": ids["stale"], "state": "superseded", "reason": "merge request has a newer head"},
        "pending": {"id": ids["pending"], "state": "pending_approval", "reason": None},
        "published": {"id": ids["published"], "state": "published", "reason": None}}
    assert decisions == 0


def test_approving_a_review_of_an_older_head_supersedes_it(db_url: str) -> None:  # noqa: F811
    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        response = await client.post(f"/reviews/{ids['stale']}/approve", headers=ALICE)
        return response.status_code, await state_of(pool, ids["stale"])

    assert run(db_url, body) == (409, "superseded")


def test_schema_widens_the_checks_of_a_database_created_before_close(db_url: str) -> None:  # noqa: F811
    async def go() -> Any:
        conn = await asyncpg.connect(db_url)
        try:
            await apply_schema(conn, 256)
            await conn.execute(
                "ALTER TABLE reviews DROP CONSTRAINT reviews_state_check;"
                " ALTER TABLE reviews ADD CONSTRAINT reviews_state_check CHECK (state IN ('queued', 'failed'));"
                " ALTER TABLE hitl_decisions DROP CONSTRAINT hitl_decisions_decision_check;"
                " ALTER TABLE hitl_decisions ADD CONSTRAINT hitl_decisions_decision_check"
                " CHECK (decision IN ('approve', 'reject'))")
            await apply_schema(conn, 256)
            review = await conn.fetchval("INSERT INTO reviews (project_id, project_path, mr_iid, head_sha, state)"
                                         " VALUES (1, 'a/b', 1, 'x', 'closed') RETURNING id")
            await conn.execute("INSERT INTO hitl_decisions (review_id, username, decision)"
                               " VALUES ($1, 'alice', 'close')", review)
            try:
                await conn.execute("UPDATE reviews SET state = 'nonsense' WHERE id = $1", review)
            except asyncpg.CheckViolationError:
                return "still checked"
        finally:
            await conn.close()

    assert asyncio.run(go()) == "still checked"


def test_failed_publish_enqueue_leaves_the_review_publish_failed(db_url: str) -> None:  # noqa: F811
    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        response = await client.post(f"/reviews/{ids['pending']}/approve", headers=ALICE)
        return response.status_code, await state_of(pool, ids["pending"]), await pool.fetchval(
            "SELECT count(*) FROM hitl_decisions")

    assert run(db_url, body, FakeQueue(fail_enqueue=True)) == (503, "publish_failed", 1)


def test_retry_queues_a_failed_review_again(db_url: str) -> None:  # noqa: F811
    queue = FakeQueue()

    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        response = await client.post(f"/reviews/{ids['failed']}/retry", headers=ALICE)
        row = await pool.fetchrow("SELECT state, error, started_at FROM reviews WHERE id = $1", ids["failed"])
        return response.json(), dict(row), ids

    response, row, ids = run(db_url, body, queue)
    assert response == {"id": ids["failed"], "state": "queued"}
    assert row == {"state": "queued", "error": None, "started_at": None}
    assert queue.jobs == [("review", {"project_id": 1, "project_path": "acme/orders", "mr_iid": 1,
                                      "head_sha": "sha-failed"})]


class NotesGitLab(FakeGitLab):
    """The review graph's GitLab, which also accepts the budget status note."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/notes"):
            return httpx.Response(201, json={"id": 1})
        return super().__call__(request)


def test_retried_budget_exceeded_review_reaches_pending_approval(db_url: str, settings, monkeypatch) -> None:  # noqa: F811
    """AC-21: a spent budget ends the review's graph; after retry, with budget, the
    same review runs again from the start and reaches pending_approval."""
    monkeypatch.setattr(tests.test_graph, "FakeGitLab", NotesGitLab)
    stopped = asyncio.run(_review(db_url, settings.model_copy(update={"daily_budget_usd": 0}), AgentModel(ANSWERS)))
    review_id = stopped["review"]["id"]
    assert stopped["review"]["state"] == "budget_exceeded"

    queue = FakeQueue()

    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        response = await client.post(f"/reviews/{review_id}/retry", headers=ALICE)
        async with checkpointer(db_url) as saver:
            checkpoint = await saver.aget_tuple({"configurable": {"thread_id": str(review_id)}})
        return response.status_code, checkpoint

    assert run(db_url, body, queue) == (200, None)
    assert queue.jobs[0][1]["mr_iid"] == tests.test_graph.IID

    rerun = asyncio.run(_review(db_url, settings, AgentModel(ANSWERS)))
    assert (rerun["review"]["id"], rerun["review"]["state"]) == (review_id, "pending_approval")
    assert rerun["ran"][-1] == "hitl_gate"


def test_diff_returns_the_reviewed_diff_per_file(db_url: str) -> None:  # noqa: F811
    """FR-30: the dashboard shows the diff at the review's diff_refs; Reporter is enough."""

    async def body(client: httpx.AsyncClient, ids: dict[str, Any], pool: asyncpg.Pool) -> Any:
        await pool.execute("UPDATE reviews SET diff_refs = $2 WHERE id = $1", ids["pending"],
                           '{"base_sha": "base-1", "start_sha": "base-1", "head_sha": "sha-pending"}')
        ok = await client.get(f"/reviews/{ids['pending']}/diff", headers=BOB)
        no_refs = await client.get(f"/reviews/{ids['merged']}/diff", headers=BOB)
        anonymous = await client.get(f"/reviews/{ids['pending']}/diff")
        return ok.json(), no_refs.status_code, anonymous.status_code

    diff, no_refs, anonymous = run(db_url, body)
    assert diff == [{"old_path": "A.java", "new_path": "A.java", "diff": "@@ -1 +1 @@\n-a\n+b\n",
                     "new_file": False, "deleted_file": False, "renamed_file": False}]
    assert (no_refs, anonymous) == (409, 401)
