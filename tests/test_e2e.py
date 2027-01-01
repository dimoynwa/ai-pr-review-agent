"""Offline end-to-end (AC-3, AC-16, AC-25, NFR-2, NFR-8): signed webhook -> Redis queue
-> ARQ worker -> review -> approve -> publish, all real except GitLab and the LLM.

Needs ``docker compose up -d --wait db redis`` (uses Redis database 15, flushed).
GitLab is an ``httpx.MockTransport`` serving the fixture MR and its archives, so the
graphs come from the locked Grode; the chat model is the real LangChain OpenAI client
pointed at the fake OpenAI-compatible server through ``chat_base_url``. No network,
no API key: the fake accepts any.
"""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any

import asyncpg
import httpx
from arq import create_pool
from arq.connections import RedisSettings
from arq.worker import Worker
from pydantic import SecretStr

import app.worker
from app.api import create_app
from app.checkpoint import checkpointer
from app.db import apply_schema
from app.gitlab import GitLab
from app.graph import review_graph
from app.models import Models
from tests.fake_openai import FakeOpenAI
from tests.test_api_decisions import ALICE
from tests.test_api_decisions import gitlab as gitlab_users
from tests.test_codegraph import BASE, HEAD, PROJECT
from tests.test_graph import ANSWERS, IID, MR, ROLES
from tests.test_graph import FakeGitLab as FixtureMR
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture
from tests.test_webhook import fixture, make_settings, signed

REDIS_URL = "redis://localhost:56379/15"
PATH = "acme/orders"


class FakeGitLab(FixtureMR):
    """The fixture MR (open, at HEAD), the notes posted on it, and alice as Maintainer."""

    def __init__(self) -> None:
        super().__init__()
        self.posted: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, mr = request.url.path, f"/api/v4/projects/{PROJECT}/merge_requests/{IID}"
        if request.method == "POST":
            self.posted.append((path.rsplit("/", 1)[1], json.loads(request.content)))
            return httpx.Response(201, json={"id": len(self.posted) + 100})
        if path == mr:
            return httpx.Response(200, json=MR | {"state": "opened", "sha": HEAD})
        if path == f"{mr}/notes":
            return httpx.Response(200, json=[{"id": i + 101, "body": b["body"]}
                                             for i, (_, b) in enumerate(self.posted)])
        if path.startswith(("/api/v4/user", f"/api/v4/projects/{PROJECT}/members")):
            return gitlab_users(request)
        return super().__call__(request)


def answer(body: dict[str, Any]) -> dict[str, Any]:
    """Each specialist's canned findings, picked by the reviewer its system prompt names."""
    prompt = body["messages"][0]["content"]
    return {"findings": next(ANSWERS[a] for a, role in ROLES.items() if role in prompt)}


def delivery(webhook_id: str) -> tuple[bytes, dict[str, str]]:
    payload = copy.deepcopy(fixture("mr_open.json"))
    payload["project"] |= {"id": PROJECT, "path_with_namespace": PATH}
    payload["object_attributes"] |= {"iid": IID, "last_commit": {"id": HEAD}}
    return signed(payload, webhook_id=webhook_id)


async def _end_to_end(url: str, openai: FakeOpenAI) -> dict[str, Any]:
    settings = make_settings(
        database_url=SecretStr(url), redis_url=REDIS_URL, gitlab_project_allowlist=[PATH],
        chat_model="openai:gpt-4o-mini", chat_api_key=SecretStr("fake-key"),
        chat_base_url=openai.base_url, grode_timeout_seconds=120)
    fake = FakeGitLab()
    transport = httpx.MockTransport(fake)
    redis_settings = RedisSettings.from_dsn(REDIS_URL)
    async with (asyncpg.create_pool(url, min_size=1, max_size=10) as pool, checkpointer(url) as saver,
                GitLab(settings, pool, backoff=0, transport=transport) as gitlab):
        async with pool.acquire() as conn:
            await apply_schema(conn, 256)
        queue = await create_pool(redis_settings)
        await queue.flushdb()
        ctx = {"settings": settings, "pool": pool, "saver": saver, "gitlab": gitlab,
               "graph": review_graph(saver, pool, gitlab, Models(settings, pool), settings, backoff=0)}

        async def drain() -> list[Any]:
            """Run every queued job in a burst worker, as ``arq app.worker.WorkerSettings`` would."""
            worker = Worker([app.worker.review, app.worker.publish], redis_pool=queue, burst=True,
                            handle_signals=False, ctx=dict(ctx), poll_delay=0.05)
            await worker.main()
            return [r.result for r in await queue.all_job_results()]

        api = create_app(settings, queue, pool, transport=transport)
        async with api.router.lifespan_context(api), httpx.AsyncClient(
                transport=httpx.ASGITransport(api), base_url="http://api") as client:
            # Two deliveries of the same MR head (GitLab's retry reuses the id; a second
            # hook does not), then the retry of the first.
            answers = [(await client.post("/webhook", content=body, headers=headers)).json()
                       for body, headers in (delivery("msg_1"), delivery("msg_2"), delivery("msg_1"))]
            reviewed = await drain()
            [review] = await pool.fetch("SELECT id, state FROM reviews")
            await queue.flushdb()  # forget the review jobs' results
            approvals = [await client.post(f"/reviews/{review['id']}/approve", headers=ALICE)
                         for _ in range(2)]
            published = await drain()
            await queue.flushdb()
            await queue.enqueue_job("publish", review_id=review["id"])  # a duplicate publish job
            again = await drain()
        await queue.aclose()
        return {"answers": answers, "reviewed": reviewed, "review": review,
                "approvals": [a.status_code for a in approvals], "published": published, "again": again,
                "state": await pool.fetchval("SELECT state FROM reviews"), "posted": fake.posted,
                "findings": await pool.fetch("SELECT * FROM findings"),
                "downloads": fake.downloads,
                "llm": await pool.fetch("SELECT agent, outcome FROM agent_events WHERE event_type = 'llm.call'")}


def test_webhook_to_published_review_offline(db_url: str) -> None:  # noqa: F811
    with FakeOpenAI(tool_args=answer) as openai:
        out = asyncio.run(_end_to_end(db_url, openai))

    assert [a.get("status") for a in out["answers"]] == ["enqueued", "enqueued", "duplicate"]
    # Two review jobs, one review: the second found it running or finished.
    assert len(out["reviewed"]) == 2 and "pending_approval" in out["reviewed"]
    assert out["review"]["state"] == "pending_approval"
    assert sorted(out["downloads"]) == sorted([HEAD, BASE])  # each graph built once, from the archives

    # Every LLM call went to the fake server through chat_base_url, once per specialist.
    chats = [r for r in openai.requests if r[0] == "/v1/chat/completions"]
    assert len(chats) == len(openai.requests) == 4
    assert {auth for _, auth, _ in chats} == {"Bearer fake-key"}
    assert sorted(r["agent"] for r in out["llm"]) == sorted(ROLES)
    assert all(r["outcome"] == "ok" for r in out["llm"])

    # One approval, one publication; a duplicate publish job posts nothing more.
    assert out["approvals"] == [200, 409]
    assert out["published"] == ["published"] and out["again"] == ["published"]
    assert out["state"] == "published"
    kinds = [kind for kind, _ in out["posted"]]
    inline = [f for f in out["findings"] if f["fingerprint"]]
    assert kinds.count("notes") == 1 and kinds.count("discussions") == len(inline) >= 1
