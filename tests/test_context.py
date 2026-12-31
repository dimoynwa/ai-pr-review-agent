"""Contract for the Grode review context (FR-17, FR-33, FR-34, AC-12, AC-33, AC-34).

Needs ``docker compose up -d --wait db redis``. GitLab is an ``httpx.MockTransport``
serving the fixture ``tests/fixtures/java_repo`` (head and base) packed at test
time; the diffs are computed from the two sides; Grode is the locked one. No network.
"""

from __future__ import annotations

import asyncio
import difflib
from typing import Any

import asyncpg
import grode
import httpx
import pytest

import app.context
from app.context import UNAVAILABLE, GrodeRetriever, map_diff, touched_lines
from app.db import apply_schema
from app.gitlab import GitLab
from app.review_context import ReviewContext, estimate_tokens
from tests.test_codegraph import BASE, FIXTURE, HEAD, PROJECT, FakeArchives
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture

REFS = {"head_sha": HEAD, "base_sha": BASE, "start_sha": BASE}
YAML = "src/main/resources/application.yml"


def fixture_diffs() -> list[dict[str, Any]]:
    """The MR's per-file diffs as GitLab returns them (``diff`` from ``@@`` on)."""
    sides = {s: {p.relative_to(FIXTURE / s).as_posix() for p in (FIXTURE / s).rglob("*") if p.is_file()}
             for s in ("base", "head")}
    diffs = []
    for path in sorted(sides["base"] | sides["head"]):
        old = (FIXTURE / "base" / path).read_text().splitlines() if path in sides["base"] else []
        new = (FIXTURE / "head" / path).read_text().splitlines() if path in sides["head"] else []
        if old != new:
            hunks = list(difflib.unified_diff(old, new, lineterm=""))[2:]  # no ---/+++ lines
            diffs.append({"old_path": path, "new_path": path, "diff": "\n".join(hunks),
                          "new_file": not old, "deleted_file": not new})
    return diffs


@pytest.fixture(scope="module")
def graphs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    out = tmp_path_factory.mktemp("graphs")
    loaded = {}
    for side in ("head", "base"):
        grode.index(FIXTURE / side, out / f"{side}.jsonl", include_tests=True, workers=1)
        loaded[side] = grode.load(out / f"{side}.jsonl")
    return loaded


def test_touched_lines_counts_the_position_of_a_deletion() -> None:
    diff = "@@ -10,3 +10,3 @@\n keep\n-gone\n+new\n keep\n@@ -20,2 +20,1 @@\n keep\n-gone\n"
    added, removed = touched_lines(diff)
    assert removed == {11, 21}
    assert added == {11, 21}  # line 11 added; 21 is where line 21 was removed


def test_map_diff_classifies_methods_by_span(graphs: dict[str, Any]) -> None:
    changed, unmapped = map_diff(fixture_diffs(), graphs["head"], graphs["base"])
    kinds = {c.id.removeprefix("com.acme.orders."): c.kind for c in changed}
    assert kinds == {
        "OrderService#place(Order)": "modified",
        "OrderService#history(String)": "modified",
        "OrderService#count(String)": "added",
        "OrderService#legacyDiscount(Order)": "deleted",
        "OrderRepository#deleteAll()": "deleted",
        "Archive#nightly()": "added",
    }
    # Customer.java is touched, but its Lombok getters/setters and constructor are synthetic.
    assert not [c for c in changed if "Customer" in c.id]
    assert unmapped == [YAML]  # YAML maps to no method
    place = next(c for c in changed if c.id.endswith("place(Order)"))
    assert (place.path, place.start_line, place.end_line) == (
        "src/main/java/com/acme/orders/OrderService.java", 14, 19)


async def _retrieve(url: str, settings, archives: FakeArchives, **overrides: Any):
    conn = await asyncpg.connect(url)
    try:
        await apply_schema(conn, 256)
        settings = settings.model_copy(update={"grode_timeout_seconds": 120} | overrides)
        async with GitLab(settings, conn, backoff=0, transport=httpx.MockTransport(archives)) as gitlab:
            context = await GrodeRetriever(gitlab, conn, settings).retrieve(PROJECT, REFS, fixture_diffs())
        events = await conn.fetch("SELECT detail FROM agent_events WHERE event_type = 'grode.query' ORDER BY ts")
        return context, events
    finally:
        await conn.close()


def _item(context: ReviewContext, method: str) -> str:
    [item] = [i for i in context.items if i.kind == "method" and f"orders.{method} " in i.title]
    return item.text


def test_context_per_changed_method(db_url: str, settings) -> None:  # noqa: F811
    archives = FakeArchives()
    context, events = asyncio.run(_retrieve(db_url, settings, archives))
    assert context.source == "grode" and not context.capped

    place = _item(context, "OrderService#place(Order)")
    assert "if (order.subtotalCents() < MIN_SUBTOTAL_CENTS) {" in place  # sliced by span
    assert "--- caller OrderController#create(Order)" in place
    assert "orders.place(order);" in place  # the caller's source
    assert "POST /orders" in place
    assert "OrderServiceTest#placeSavesTheOrder()" in place  # covering test
    assert "framework-invoked" not in place

    history = _item(context, "OrderService#history(String)")
    assert "--- caller OrderController#history(String)" in history
    assert "callers changed in this MR, shown on their own: OrderService#count(String)" in history
    assert "--- caller OrderService#count" not in history  # not repeated
    assert "GET /customers/{}/orders" in history
    assert "--- I/O it reaches\nOrderService#history(String) [db, db.read]" in history

    count = _item(context, "OrderService#count(String)")
    assert "callers may be incomplete" in count  # Archive#report's unresolved lookup.service().count()
    assert "I/O it reaches\nOrderService#history(String) [db, db.read]" in count  # one step on
    assert "callers may be incomplete" not in place  # its only unresolved call is a library one

    nightly = _item(context, "Archive#nightly()")
    assert "no static callers; may be framework-invoked (role.scheduled)" in nightly
    assert "dead" not in nightly

    dead = _item(context, "OrderService#legacyDiscount(Order)")
    assert "no base caller survives into head" in dead
    assert "return order.subtotalCents() / 20;" in dead  # source from the base snapshot

    live = _item(context, "OrderRepository#deleteAll()")
    assert "1 base caller(s) survive into head" in live
    assert "--- surviving caller Archive#purge()" in live and "repository.deleteAll();" in live

    [yaml] = [i for i in context.items if i.kind == "file"]
    assert yaml.title == f"file {YAML}" and "min-subtotal-cents: 500" in yaml.text

    # Each graph loaded once, its queries as one grode.query event.
    assert sorted(e["detail"].count('"side": "head"') for e in events) == [0, 1]
    assert len(events) == 2

    again, _ = asyncio.run(_retrieve(db_url, settings, archives))
    assert archives.downloads == [HEAD, BASE]  # the second review downloaded nothing
    assert again == context
    assert ReviewContext.from_json(context.to_json()) == context


def test_small_cap_lists_the_rest_by_signature(db_url: str, settings) -> None:  # noqa: F811
    context, events = asyncio.run(_retrieve(db_url, settings, FakeArchives(), max_context_tokens=300))
    assert context.capped
    assert estimate_tokens(context.render()) <= 300  # omitted titles included
    assert any(title.startswith(("modified com.acme", "added com.acme", "deleted com.acme"))
               for title in context.omitted)
    assert 'capped="true"' in context.render()
    assert len(events) == 2


def test_graph_build_failure_gives_diff_only_context(db_url: str, settings) -> None:  # noqa: F811
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    context, events = asyncio.run(_retrieve(db_url, settings, refuse))
    [note] = context.items
    assert note.kind == "note" and note.title == UNAVAILABLE
    assert events == []


def test_query_failure_gives_diff_only_context(db_url: str, settings, monkeypatch) -> None:  # noqa: F811
    def broken(self, *args: Any) -> list[Any]:
        raise grode.Refusal("bad query")

    monkeypatch.setattr(app.context._Queries, "reached", broken)
    context, _ = asyncio.run(_retrieve(db_url, settings, FakeArchives()))
    assert [i.title for i in context.items] == [UNAVAILABLE]
