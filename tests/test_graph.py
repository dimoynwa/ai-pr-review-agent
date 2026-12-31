"""Contract for the review graph (FR-6, FR-11, FR-17, FR-34, AC-4, AC-5, AC-6, AC-34, AC-37).

Needs ``docker compose up -d --wait db redis``. GitLab is an ``httpx.MockTransport``
serving one MR of the fixture project ``tests/fixtures/java_repo`` (its diffs and
head/base archives); the chat model is a fake that answers per specialist;
Grode is the locked one. No network.
"""

from __future__ import annotations

import asyncio
from typing import Any

import asyncpg
import httpx
from langchain_core.messages import AIMessage

import app.codegraph
import app.graph
from app.checkpoint import checkpointer
from app.config import Settings
from app.db import apply_schema
from app.gitlab import GitLab
from app.graph import review_graph, run_review, split_diff, unified_diff
from app.models import Models
from app.review_context import ReviewContext
from app.reviews import create_review, format_review, list_reviews
from tests.test_codegraph import BASE, HEAD, PROJECT, FakeArchives
from tests.test_context import fixture_diffs
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture

IID = 3
SERVICE = "src/main/java/com/acme/orders/OrderService.java"
MR = {"iid": IID, "title": "Minimum subtotal", "references": {"full": "acme/orders!3"},
      "diff_refs": {"head_sha": HEAD, "base_sha": BASE, "start_sha": BASE}}


def finding(category: str, confidence: float, line: int = 15) -> dict[str, Any]:
    return {"severity": "MEDIUM", "category": category, "summary": f"{category} issue",
            "file_path": SERVICE, "line_start": line, "line_end": line + 1, "suggestion": "",
            "confidence": confidence, "rationale": "fixture"}


ROLES = {"security": "security reviewer", "quality": "code quality reviewer",
         "tests": "test reviewer", "docs": "docs reviewer"}


class AgentModel:
    """Fake chat model shared by the four specialists: answers by the reviewer the
    system prompt names; ``"hang"`` sleeps past any test timeout."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, Any]] = []
        self.running = self.most_at_once = 0

    def bind_tools(self, tools: Any, tool_choice: Any = None) -> AgentModel:
        return self

    async def ainvoke(self, messages: Any, **kwargs: Any) -> AIMessage:
        prompt = messages[0].content
        agent = next(a for a, role in ROLES.items() if role in prompt)
        self.calls.append((agent, messages))
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        try:
            await asyncio.sleep(0.2)  # long enough for the parallel branches to overlap
            answer = self.answers.get(agent, [])
            if answer == "hang":
                await asyncio.sleep(30)
            return AIMessage(content="", tool_calls=[
                {"name": "Findings", "args": {"findings": answer}, "id": f"call-{agent}"}],
                usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110})
        finally:
            self.running -= 1


class FakeGitLab(FakeArchives):
    """The MR, its diffs and its archives."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        mr_path = f"/api/v4/projects/{PROJECT}/merge_requests/{IID}"
        if request.url.path == mr_path:
            return httpx.Response(200, json=MR)
        if request.url.path == f"{mr_path}/diffs":
            return httpx.Response(200, json=fixture_diffs())
        return super().__call__(request)


class WorkerKilled(BaseException):
    """A worker killed mid-review: not an Exception, so nothing records it as failed."""


ANSWERS = {"security": [finding("logic-error", 0.9)], "quality": [finding("logic-error", 0.6)],
           "tests": [finding("missing-test", 0.8, line=25)], "docs": []}


async def _review(url: str, settings: Settings, model: AgentModel, grode_timeout: int = 120,
                  **run: Any) -> dict[str, Any]:
    settings = settings.model_copy(update={"grode_timeout_seconds": grode_timeout})
    async with asyncpg.create_pool(url, min_size=1, max_size=8) as pool, checkpointer(url) as saver:
        async with pool.acquire() as conn:
            await apply_schema(conn, 256)
        async with GitLab(settings, pool, backoff=0,
                          transport=httpx.MockTransport(FakeGitLab())) as client:
            review_id = await create_review(pool, PROJECT, MR, IID)
            graph = review_graph(saver, pool, client, Models(settings, pool, chat_model=model),
                                 settings, **({"backoff": 0} | run))
            ran: list[str] = []
            try:
                state = await run_review(graph, pool, review_id, PROJECT, IID, on_node=ran.append)
            except (Exception, WorkerKilled) as exc:
                state = {"error": exc}
        rows = {
            "review": await pool.fetchrow("SELECT * FROM reviews WHERE id = $1", review_id),
            "findings": await pool.fetch("SELECT * FROM findings WHERE review_id = $1", review_id),
            "events": await pool.fetch("SELECT event_type, agent, outcome FROM agent_events"
                                       " WHERE review_id = $1 ORDER BY ts", review_id),
            "grode": await pool.fetch("SELECT outcome FROM agent_events WHERE event_type = 'grode.index'"),
            "show": await format_review(pool, review_id), "list": await list_reviews(pool),
        }
    return {"state": state, "ran": ran, **rows}


def _count(events: list[asyncpg.Record], kind: str) -> int:
    return sum(e["event_type"] == kind for e in events)


def test_diff_round_trip() -> None:
    diffs = fixture_diffs()
    back = split_diff(unified_diff(diffs))
    assert [(d["old_path"], d["new_path"]) for d in back] == [(d["old_path"], d["new_path"]) for d in diffs]
    assert [d["diff"].rstrip("\n") for d in back] == [d["diff"].rstrip("\n") for d in diffs]


def test_review_runs_specialists_in_parallel_and_waits_for_approval(db_url: str, settings) -> None:  # noqa: F811
    model = AgentModel(ANSWERS)
    out = asyncio.run(_review(db_url, settings, model))
    review, state = out["review"], out["state"]

    assert review["state"] == "pending_approval" and state["status"] == "pending_approval"
    assert not review["partial"] and list(review["failed_agents"]) == []
    assert sorted(a for a, _ in model.calls) == ["docs", "quality", "security", "tests"]
    assert model.most_at_once == 4  # the four specialists ran at once
    assert out["ran"][:3] == ["fetch_mr", "gates", "build_context"] and out["ran"][-2:] == ["aggregate", "hitl_gate"]

    # security and quality reported the same lines and category: one finding, both agents.
    kept = sorted((f["agent_type"], f["category"], list(f["agreed_agents"])) for f in out["findings"])
    assert kept == [("security", "logic-error", ["quality"]), ("tests", "missing-test", [])]

    context = ReviewContext.from_json(review["context"])
    assert context.source == "grode" and any("OrderService#place(Order)" in i.title for i in context.items)
    events = out["events"]
    assert _count(events, "llm.call") == 4
    assert _count(events, "span.start") == _count(events, "span.end") == 9
    assert _count(events, "grode.query") == 2

    assert "pending_approval" in out["list"]
    assert "state=pending_approval" in out["show"] and "agreed_agents=['quality']" in out["show"]
    assert "modified com.acme.orders.OrderService#place(Order)" in out["show"]
    assert "caller OrderController#create(Order)" in out["show"]  # context summary: callers


def test_context_reaches_the_model_masked(db_url: str, settings) -> None:  # noqa: F811
    model = AgentModel({})
    asyncio.run(_review(db_url, settings, model))
    sent = [messages[1].content for _, messages in model.calls]
    assert all("--- surviving caller Archive#purge()" in text for text in sent)  # the context
    assert all("[MASKED:secret]" in text and "Xq7rT2mZ9vB4nK8wL3pYa1Fd" not in text for text in sent)


def test_restarted_review_calls_no_specialist_again(db_url: str, settings, monkeypatch) -> None:  # noqa: F811

    real = app.graph.aggregate

    def killed(*args: Any) -> Any:
        raise WorkerKilled("killed before aggregate")

    monkeypatch.setattr(app.graph, "aggregate", killed)
    first = AgentModel(ANSWERS)
    out = asyncio.run(_review(db_url, settings, first))
    assert isinstance(out["state"]["error"], WorkerKilled) and len(first.calls) == 4
    assert out["review"]["state"] == "running"  # a killed worker writes nothing more

    monkeypatch.setattr(app.graph, "aggregate", real)
    second = AgentModel(ANSWERS)
    out = asyncio.run(_review(db_url, settings, second))
    assert second.calls == []  # resumed after the specialists
    assert out["ran"] == ["aggregate", "hitl_gate"]
    assert out["review"]["state"] == "pending_approval" and len(out["findings"]) == 2


def test_failed_specialist_gives_a_partial_review(db_url: str, settings) -> None:  # noqa: F811
    out = asyncio.run(_review(db_url, settings, AgentModel(ANSWERS | {"docs": "hang"}),
                              timeout=0.5, retries=0))
    review = out["review"]
    assert review["state"] == "pending_approval"
    assert review["partial"] and list(review["failed_agents"]) == ["docs"]
    assert len(out["findings"]) == 2  # the other specialists' findings are kept


def test_graph_unavailable_gives_diff_only_context(db_url: str, settings, monkeypatch) -> None:  # noqa: F811
    # Grode runs past GRODE_TIMEOUT_SECONDS: it is killed and the review goes on (AC-37).
    monkeypatch.setitem(app.codegraph.code_graph.__kwdefaults__, "target",
                        "tests.test_codegraph:sleepy_index")
    model = AgentModel(ANSWERS)
    out = asyncio.run(_review(db_url, settings, model, grode_timeout=1))
    assert out["review"]["state"] == "pending_approval"
    context = ReviewContext.from_json(out["review"]["context"])
    assert [i.title for i in context.items] == ["graph context unavailable"]
    assert [r["outcome"] for r in out["grode"]][0].startswith("timeout")
    assert len(model.calls) == 4
