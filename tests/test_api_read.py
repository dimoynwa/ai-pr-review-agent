"""Read API contract (FR-15, FR-21, FR-24, FR-31, NFR-3, AC-13, AC-19, AC-22).

Needs ``docker compose up -d --wait db redis``. GitLab is an ``httpx.MockTransport``:
``alice`` is Developer on project 1 and no member of project 2.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api import create_app
from app.db import SchemaError, apply_schema
from app.events import record_event
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture
from tests.test_webhook import FakeQueue, make_settings

TOKEN = "glpat-alice-secret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
LEVELS = {1: 30}  # project id -> alice's access level; anything else: not a member


def gitlab(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/api/v4/user":
        if request.headers.get("authorization") == f"Bearer {TOKEN}":
            return httpx.Response(200, json={"id": 7, "username": "alice"})
        return httpx.Response(401, json={"message": "401 Unauthorized"})
    if path == "/api/v4/users":
        return httpx.Response(200, json=[{"id": 7, "username": request.url.params["username"]}])
    if path.startswith("/api/v4/projects/") and path.endswith("/members/all/7"):
        level = LEVELS.get(int(path.split("/")[4]))
        return httpx.Response(200, json={"access_level": level}) if level else httpx.Response(404)
    return httpx.Response(404)


async def seed(conn: asyncpg.Connection) -> dict[str, int]:
    """Review ``a`` (project 1, pending, one finding, three events) and ``b`` (project 2)."""
    ids = {}
    for key, pid, path, state in (("a", 1, "acme/orders", "pending_approval"),
                                  ("b", 2, "acme/secret", "pending_approval"),
                                  ("c", 1, "acme/orders", "published")):
        ids[key] = await conn.fetchval(
            "INSERT INTO reviews (project_id, project_path, mr_iid, head_sha, state)"
            " VALUES ($1, $2, 1, $3, $4) RETURNING id", pid, path, f"sha-{key}", state)
    await conn.execute(
        "INSERT INTO findings (review_id, agent_type, severity, category, summary, file_path,"
        " line_start, line_end, confidence, rationale)"
        " VALUES ($1, 'security', 'HIGH', 'injection', 'SQL built from input', 'A.java', 3, 4, 0.9,"
        " 'user input reaches the query')", ids["a"])
    # Inserted out of order: the API must sort by ts.
    for ago, agent, event, cost in ((2, "security", "llm.call", 0.25),
                                    (3, "review", "span.start", 0),
                                    (1, "quality", "llm.call", 0.5)):
        await conn.execute(
            "INSERT INTO agent_events (ts, review_id, project, agent, event_type, cost_usd)"
            " VALUES (now() - make_interval(secs => $1), $2, 'acme/orders', $3, $4, $5)",
            ago, ids["a"], agent, event, cost)
    await record_event(conn, project="acme/secret", type="llm.call", review_id=ids["b"],
                       agent="docs", cost_usd=1.0)
    return ids


def run(url: str, body: Callable[[httpx.AsyncClient, dict[str, int]], Awaitable[Any]]) -> Any:
    """``body(client, review_ids)`` against the app on a seeded database."""

    async def go() -> Any:
        async with asyncpg.create_pool(url, min_size=1, max_size=4) as pool:
            async with pool.acquire() as conn:
                await apply_schema(conn, 256)
                ids = await seed(conn)
            app = create_app(make_settings(daily_budget_usd=5), FakeQueue(), pool,
                             transport=httpx.MockTransport(gitlab))
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://api") as client:
                return await body(client, ids)

    return asyncio.run(go())


def test_every_read_route_needs_a_valid_token(db_url: str, caplog) -> None:  # noqa: F811
    """AC-19; NFR-3: the token is neither logged nor written to agent_events."""
    caplog.set_level(logging.DEBUG)

    async def body(client: httpx.AsyncClient, ids: dict[str, int]) -> list[tuple[str, int]]:
        paths = [r.path.replace("{review_id}", str(ids["a"])) for r in client._transport.app.routes
                 if isinstance(r, APIRoute) and "GET" in r.methods and r.path not in ("/webhook", "/health")]
        assert sorted(paths) == sorted(["/reviews", f"/reviews/{ids['a']}",
                                        f"/reviews/{ids['a']}/events", f"/reviews/{ids['a']}/diff", "/costs"])
        results = []
        for headers in ({}, {"Authorization": "Bearer glpat-wrong"}, {"Authorization": TOKEN}):
            results += [(p, (await client.get(p, headers=headers)).status_code) for p in paths]
        assert (await client.get("/health")).status_code == 200
        return results

    results = run(db_url, body)
    assert {status for _, status in results} == {401}
    events = asyncio.run(_fetch(db_url, "SELECT outcome FROM agent_events WHERE event_type = 'gitlab.call'"))
    assert "GET /user error: HTTP 401" in {e["outcome"] for e in events}
    assert not [e for e in events if "glpat" in (e["outcome"] or "")]
    assert "glpat" not in caplog.text


def test_reviews_of_unreadable_projects_are_403_and_absent_from_lists(db_url: str) -> None:  # noqa: F811
    """AC-22."""

    async def body(client: httpx.AsyncClient, ids: dict[str, int]) -> dict[str, Any]:
        return {
            "pending": (await client.get("/reviews?state=pending_approval", headers=AUTH)).json(),
            "all": (await client.get("/reviews", headers=AUTH)).json(),
            "by_project": (await client.get("/reviews?project=acme/secret", headers=AUTH)).json(),
            "by_id": (await client.get("/reviews?project=1&state=published", headers=AUTH)).json(),
            "read": (await client.get(f"/reviews/{ids['b']}", headers=AUTH)).status_code,
            "events": (await client.get(f"/reviews/{ids['b']}/events", headers=AUTH)).status_code,
            "missing": (await client.get("/reviews/999999", headers=AUTH)).status_code,
            "ids": ids,
        }

    got = run(db_url, body)
    ids = got["ids"]
    assert [r["id"] for r in got["pending"]] == [ids["a"]]
    assert got["pending"][0] | {"created_at": None, "updated_at": None} == {
        "id": ids["a"], "project_id": 1, "project_path": "acme/orders", "mr_iid": 1, "head_sha": "sha-a",
        "state": "pending_approval", "partial": False, "failed_agents": [], "overall_confidence": None,
        "error": None, "created_at": None, "updated_at": None, "findings": 1}
    assert [r["id"] for r in got["all"]] == [ids["c"], ids["a"]]
    assert got["by_project"] == []
    assert [r["id"] for r in got["by_id"]] == [ids["c"]]
    assert (got["read"], got["events"], got["missing"]) == (403, 403, 404)


def test_review_shows_findings_total_cost_and_events_in_time_order(db_url: str) -> None:  # noqa: F811
    """AC-13, FR-21."""

    async def body(client: httpx.AsyncClient, ids: dict[str, int]) -> tuple[Any, Any]:
        review = (await client.get(f"/reviews/{ids['a']}", headers=AUTH)).json()
        events = (await client.get(f"/reviews/{ids['a']}/events", headers=AUTH)).json()
        return review, events

    review, events = run(db_url, body)
    assert review["total_cost_usd"] == 0.75
    assert "context" not in review
    assert [(f["severity"], f["summary"], f["rationale"]) for f in review["findings"]] == [
        ("HIGH", "SQL built from input", "user input reaches the query")]
    assert [(e["agent"], e["event_type"]) for e in events] == [
        ("review", "span.start"), ("security", "llm.call"), ("quality", "llm.call")]
    assert [e["ts"] for e in events] == sorted(e["ts"] for e in events)


def test_costs_show_today_budget_and_spend_per_day_and_agent(db_url: str) -> None:  # noqa: F811
    """FR-31: any authenticated user, also one with no project access."""

    async def body(client: httpx.AsyncClient, ids: dict[str, int]) -> Any:
        async with asyncpg.create_pool(db_url, min_size=1, max_size=1) as pool:
            await pool.execute("INSERT INTO agent_events (ts, project, agent, event_type, cost_usd)"
                               " VALUES (now() - interval '30 days', 'x', 'security', 'llm.call', 100)")
        return (await client.get("/costs", headers=AUTH)).json()

    costs = run(db_url, body)  # the 30-day-old $100 is outside the window
    assert costs["daily_budget_usd"] == 5
    assert costs["today_usd"] == pytest.approx(1.75)
    assert [(d["cost_usd"]) for d in costs["by_day"]] == [pytest.approx(1.75)]
    assert {a["agent"]: a["cost_usd"] for a in costs["by_agent"]} == {
        "docs": 1.0, "quality": 0.5, "security": 0.25, "review": 0, "api": 0}  # api: token checks


def test_startup_makes_the_workers_checks(db_url: str) -> None:  # noqa: F811
    """Without injected dependencies the API applies the schema, checks the vector
    size and opens Redis and the database; Swagger lists the read routes."""
    settings = make_settings(database_url=SecretStr(db_url))
    with TestClient(create_app(settings, transport=httpx.MockTransport(gitlab))) as client:
        spec = client.get("/openapi.json").json()
        assert {"/reviews", "/reviews/{review_id}", "/reviews/{review_id}/events", "/costs"} <= set(spec["paths"])
        assert client.get("/docs").status_code == 200
        assert client.get("/reviews").status_code == 401
        assert client.get("/reviews", headers=AUTH).status_code == 200
    with pytest.raises(SchemaError, match="EMBEDDING_DIMENSIONS=512"):
        with TestClient(create_app(settings.model_copy(update={"embedding_dimensions": 512}))):
            pass


async def _fetch(url: str, query: str) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(url)
    try:
        return await conn.fetch(query)
    finally:
        await conn.close()
