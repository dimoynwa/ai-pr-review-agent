"""Contract for the GitLab REST client (FR-7, FR-20, NFR-6).

GitLab is replaced by ``httpx.MockTransport``; events go to a throwaway compose
database (``docker compose up -d --wait db redis``).
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest

from app.db import apply_schema
from app.gitlab import GitLab, GitLabError, format_mr, line_counts

ADMIN_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost:55432/postgres"
)
TEST_DB = "ai_pr_review_test_gitlab"
Handler = Callable[[httpx.Request], httpx.Response]


async def _recreate_test_database() -> None:
    admin = await asyncpg.connect(ADMIN_URL)
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {TEST_DB}")
    finally:
        await admin.close()


@pytest.fixture
def db_url() -> str:
    asyncio.run(_recreate_test_database())
    return urlsplit(ADMIN_URL)._replace(path=f"/{TEST_DB}").geturl()


def _run(db_url, settings, handler: Handler, scenario):
    """Run ``scenario(gitlab)``; return its result and the recorded events."""

    async def go():
        conn = await asyncpg.connect(db_url)
        try:
            await apply_schema(conn, 256)
            async with GitLab(
                settings, conn, backoff=0, transport=httpx.MockTransport(handler)
            ) as gitlab:
                try:
                    result = await scenario(gitlab)
                except GitLabError as exc:
                    result = exc
            events = await conn.fetch(
                "SELECT project, event_type, agent, latency_ms, outcome"
                " FROM agent_events ORDER BY ts"
            )
            return result, events
        finally:
            await conn.close()

    return asyncio.run(go())


def _sequence(*responses: httpx.Response | Exception) -> tuple[Handler, list]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        item = responses[min(len(seen), len(responses)) - 1]
        if isinstance(item, Exception):
            raise item
        return item

    return handler, seen


MR = {"title": "Add X", "state": "opened", "draft": False,
      "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": "h"}}


def test_two_503s_then_200_succeeds_and_records_every_attempt(db_url, settings) -> None:
    handler, seen = _sequence(
        httpx.Response(503), httpx.Response(503), httpx.Response(200, json=MR)
    )
    result, events = _run(db_url, settings, handler,
                          lambda g: g.merge_request("group/project", 7))
    assert result == MR
    assert len(seen) == 3
    assert seen[0].url.raw_path == b"/api/v4/projects/group%2Fproject/merge_requests/7"
    assert seen[0].headers["PRIVATE-TOKEN"] == "test-token"
    path = "/projects/group%2Fproject/merge_requests/7"
    assert [e["outcome"] for e in events] == [
        f"GET {path} error: HTTP 503", f"GET {path} error: HTTP 503", f"GET {path} ok"
    ]
    assert {(e["project"], e["event_type"], e["agent"]) for e in events} == {
        ("group/project", "gitlab.call", "gitlab")
    }
    assert all(e["latency_ms"] is not None for e in events)
    assert "test-token" not in " ".join(e["outcome"] for e in events)


def test_fourth_failure_raises_after_three_retries(db_url, settings) -> None:
    handler, seen = _sequence(httpx.Response(503))
    result, events = _run(db_url, settings, handler,
                          lambda g: g.merge_request("group/project", 7))
    assert isinstance(result, GitLabError) and result.status == 503
    assert len(seen) == 4 and len(events) == 4


def test_transport_errors_are_retried(db_url, settings) -> None:
    handler, seen = _sequence(httpx.ConnectTimeout("slow"), httpx.Response(200, json=MR))
    result, events = _run(db_url, settings, handler,
                          lambda g: g.merge_request(1, 7))
    assert result == MR
    assert "ConnectTimeout" in events[0]["outcome"]
    assert events[1]["outcome"].endswith(" ok")


def test_client_errors_are_not_retried(db_url, settings) -> None:
    handler, seen = _sequence(httpx.Response(404))
    result, events = _run(db_url, settings, handler, lambda g: g.merge_request(1, 7))
    assert isinstance(result, GitLabError) and result.status == 404
    assert len(seen) == 1 and len(events) == 1


def test_lists_follow_every_page(db_url, settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params["page"]
        assert request.url.params["per_page"] == "100"
        if page == "1":
            return httpx.Response(200, json=[{"id": 1}], headers={"X-Next-Page": "2"})
        return httpx.Response(200, json=[{"id": 2}], headers={"X-Next-Page": ""})

    result, events = _run(db_url, settings, handler, lambda g: g.discussions(1, 7))
    assert result == [{"id": 1}, {"id": 2}]
    assert len(events) == 2


def test_positioned_discussion_uses_diff_refs(db_url, settings) -> None:
    handler, seen = _sequence(httpx.Response(201, json={"id": "d1"}))
    result, _ = _run(db_url, settings, handler, lambda g: g.create_discussion(
        1, 7, "finding", diff_refs=MR["diff_refs"], new_path="a.py", new_line=12,
    ))
    assert result == {"id": "d1"}
    assert seen[0].method == "POST"
    assert json.loads(seen[0].content) == {"body": "finding", "position": {
        "position_type": "text", "base_sha": "b", "start_sha": "s", "head_sha": "h",
        "new_path": "a.py", "old_path": "a.py", "new_line": 12,
    }}


@pytest.mark.parametrize(
    ("users", "member", "expected"),
    [
        ([{"id": 5}], httpx.Response(200, json={"access_level": 40}), 40),
        ([{"id": 5}], httpx.Response(404), 0),
        ([], None, 0),
    ],
)
def test_access_level(db_url, settings, users, member, expected) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/users":
            assert request.url.params["username"] == "alice"
            return httpx.Response(200, json=users)
        assert request.url.path == "/api/v4/projects/1/members/all/5"
        return member

    result, _ = _run(db_url, settings, handler, lambda g: g.access_level(1, "alice"))
    assert result == expected


def test_mr_summary_counts_lines() -> None:
    diff = "@@ -1,2 +1,3 @@\n context\n-old\n+new\n+more\n"
    assert line_counts(diff) == (2, 1)
    text = format_mr(MR, [{"new_path": "a.py", "old_path": "a.py", "diff": diff}])
    assert "draft:     false" in text and "head_sha:  h" in text
    assert "+2     -1     a.py" in text and "total:     +2 -1" in text


def test_archive_streams_to_a_file_and_is_retried(db_url, settings, tmp_path) -> None:
    body = b"\x1f\x8b" + bytes(range(256)) * 400
    handler, seen = _sequence(httpx.Response(503), httpx.Response(200, content=body))
    dest = tmp_path / "archive.tar.gz"
    result, events = _run(db_url, settings, handler,
                          lambda g: g.archive(7, "abc123", dest, max_bytes=len(body)))
    assert result == len(body) and dest.read_bytes() == body
    assert seen[0].url.path == "/api/v4/projects/7/repository/archive.tar.gz"
    assert seen[0].url.params["sha"] == "abc123"
    path = "/projects/7/repository/archive.tar.gz"
    assert [e["outcome"] for e in events] == [f"GET {path} error: HTTP 503", f"GET {path} ok"]
