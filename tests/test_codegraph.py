"""Contract for the Grode code graph of a commit (FR-18, FR-35, FR-36, FR-37, AC-35, AC-37).

Needs ``docker compose up -d --wait db redis``. GitLab is an ``httpx.MockTransport``
serving the fixture project ``tests/fixtures/java_repo`` packed at test time;
Grode is the locked one from ``uv.lock``. No network.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import re
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest

import app.codegraph
from app.codegraph import CodeGraphError, code_graph, delete_graphs_older_than, extract, grode_version
from app.db import apply_schema
from app.gitlab import GitLab
from tests.test_specialist_runner import db_url  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "java_repo"
PROJECT = 7
HEAD, BASE = "a" * 40, "b" * 40


def pack(side: str, sha: str) -> bytes:
    """The fixture side as GitLab serves it: one ``orders-<sha>/`` top directory."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        tar.add(FIXTURE / side, arcname=f"orders-{sha}")
    return buffer.getvalue()


def sleepy_index(root: Path, out: Path, **kwargs: Any) -> dict[str, Any]:
    """A stub indexer that runs past any test timeout (imported by the spawned child)."""
    time.sleep(60)
    return {}


class FakeArchives:
    """GitLab's archive endpoint for the fixture; counts downloads."""

    def __init__(self, archives: dict[str, bytes] | None = None) -> None:
        self.archives = archives or {HEAD: pack("head", HEAD), BASE: pack("base", BASE)}
        self.downloads: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/api/v4/projects/{PROJECT}/repository/archive.tar.gz"
        sha = request.url.params["sha"]
        self.downloads.append(sha)
        return httpx.Response(200, content=self.archives[sha])


async def _build(url: str, settings, archives: FakeArchives, sha: str = HEAD, **kwargs: Any):
    conn = await asyncpg.connect(url)
    try:
        await apply_schema(conn, 256)
        async with GitLab(settings, conn, backoff=0,
                          transport=httpx.MockTransport(archives)) as gitlab:
            options = {"timeout": 120, "max_bytes": 10_000_000} | kwargs
            return await code_graph(gitlab, conn, PROJECT, sha, **options)
    finally:
        await conn.close()


async def _db(url: str, query: str, *args: Any) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(url)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


def _events(url: str, kind: str) -> list[asyncpg.Record]:
    return asyncio.run(_db(url, "SELECT outcome, detail, latency_ms FROM agent_events"
                                   " WHERE event_type = $1 ORDER BY ts", kind))


@pytest.fixture
def workdirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where code_graph makes its temporary directories, to check they are removed."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def test_build_then_cache_hit(db_url: str, settings, workdirs: Path) -> None:  # noqa: F811
    archives = FakeArchives()
    first = asyncio.run(_build(db_url, settings, archives))
    second = asyncio.run(_build(db_url, settings, archives))

    assert not first.cache_hit and second.cache_hit
    assert archives.downloads == [HEAD]  # the hit downloaded nothing
    assert second.data == first.data
    assert b"com.acme.orders.OrderService#place(Order)" in first.data
    assert b"OrderServiceTest" in first.data  # test sources included
    rows = asyncio.run(_db(db_url, "SELECT grode_version, graph FROM code_graphs"))
    assert [r["grode_version"] for r in rows] == [grode_version()]
    assert gzip.decompress(rows[0]["graph"]) == first.data
    [event] = _events(db_url, "grode.index")  # one build, one event
    assert event["outcome"] == "ok" and event["latency_ms"] > 0
    assert '"nodes": ' in event["detail"] and first.stats["nodes"] > 10
    assert list(workdirs.iterdir()) == []


SERVICE = "src/main/java/com/acme/orders/OrderService.java"


def test_source_is_read_from_the_snapshot_on_a_build_and_on_a_cache_hit(
        db_url: str, settings) -> None:  # noqa: F811
    archives = FakeArchives()
    built = asyncio.run(_build(db_url, settings, archives))
    hit = asyncio.run(_build(db_url, settings, archives))
    expected = (FIXTURE / "head" / SERVICE).read_text()
    assert built.source(SERVICE) == expected
    assert hit.cache_hit and hit.source(SERVICE) == expected  # from the stored archive
    assert archives.downloads == [HEAD]
    assert hit.source("src/main/java/com/acme/orders/Missing.java") is None
    assert hit.source("src/main/java/com/acme/orders") is None  # a directory, not a file
    # The span in the graph slices the method out of that text (what T-35 does).
    lines = expected.splitlines()
    assert lines[25 - 1].strip() == "public int count(String customerId) {"


def test_source_never_follows_a_link_member() -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        top = tarfile.TarInfo("orders-x")
        top.type = tarfile.DIRTYPE
        tar.addfile(top)
        link = tarfile.TarInfo("orders-x/passwd")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    graph = app.codegraph.CodeGraph(b"", buffer.getvalue(), "v", cache_hit=True)
    assert graph.source("passwd") is None


def test_a_cached_row_without_its_snapshot_is_rebuilt(db_url: str, settings) -> None:  # noqa: F811
    archives = FakeArchives()
    asyncio.run(_build(db_url, settings, archives))
    asyncio.run(_db(db_url, "UPDATE code_graphs SET archive = NULL"))
    rebuilt = asyncio.run(_build(db_url, settings, archives))
    assert not rebuilt.cache_hit and archives.downloads == [HEAD, HEAD]
    assert rebuilt.source(SERVICE) is not None


def test_another_grode_version_rebuilds(db_url: str, settings, monkeypatch) -> None:  # noqa: F811
    archives = FakeArchives()
    asyncio.run(_build(db_url, settings, archives))
    monkeypatch.setattr(app.codegraph, "grode_version", lambda: "0000000000ff+schema9")
    rebuilt = asyncio.run(_build(db_url, settings, archives))
    assert not rebuilt.cache_hit and archives.downloads == [HEAD, HEAD]
    rows = asyncio.run(_db(db_url, "SELECT grode_version FROM code_graphs"))
    assert [r["grode_version"] for r in rows] == ["0000000000ff+schema9"]


def test_concurrent_builds_of_one_key_leave_one_row(db_url: str, settings) -> None:  # noqa: F811
    archives = FakeArchives()

    async def both():
        return await asyncio.gather(_build(db_url, settings, archives),
                                    _build(db_url, settings, archives))

    asyncio.run(both())
    rows = asyncio.run(_db(db_url, "SELECT project_id, sha FROM code_graphs"))
    assert [(r["project_id"], r["sha"]) for r in rows] == [(PROJECT, HEAD)]


def _hostile(kind: str, outside: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        def add(info: tarfile.TarInfo, data: bytes = b"pwned") -> None:
            info.size = len(data) if info.type == tarfile.REGTYPE else 0
            tar.addfile(info, io.BytesIO(data) if info.type == tarfile.REGTYPE else None)

        add(tarfile.TarInfo("orders-x/ok.txt"), b"fine")
        if kind == "absolute":
            add(tarfile.TarInfo(str(outside / "absolute.txt")))
        elif kind == "dotdot":
            add(tarfile.TarInfo("orders-x/../../dotdot.txt"))
        else:  # a link pointing outside, then a write through it
            link = tarfile.TarInfo("orders-x/link")
            link.type, link.linkname = tarfile.SYMTYPE, str(outside)
            add(link)
            add(tarfile.TarInfo("orders-x/link/through-link.txt"))
    return buffer.getvalue()


@pytest.mark.parametrize("kind", ["absolute", "dotdot", "symlink"])
def test_hostile_archive_writes_nothing_outside(kind: str, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    archive = tmp_path / "work" / "archive.tar.gz"
    archive.parent.mkdir()
    archive.write_bytes(_hostile(kind, outside))
    dest = tmp_path / "work" / "src"
    dest.mkdir()

    # 'data' refuses '..' and outside links, and strips the leading '/' of an
    # absolute name so it lands inside dest; either way nothing escapes (AC-37).
    if kind == "absolute":
        extract(archive, dest, 10_000_000)
        assert [p.name for p in dest.rglob("absolute.txt")] == ["absolute.txt"]
    else:
        with pytest.raises(CodeGraphError, match="archive refused"):
            extract(archive, dest, 10_000_000)
    assert list(outside.iterdir()) == []
    assert all(p == outside or p.is_relative_to(tmp_path / "work") for p in tmp_path.rglob("*"))
    assert not (tmp_path / "dotdot.txt").exists()


def test_hostile_archive_through_code_graph_stores_nothing(
        db_url: str, settings, workdirs: Path, tmp_path: Path) -> None:  # noqa: F811
    outside = tmp_path / "outside"
    outside.mkdir()
    archives = FakeArchives({HEAD: _hostile("dotdot", outside)})
    with pytest.raises(CodeGraphError) as raised:
        asyncio.run(_build(db_url, settings, archives))
    assert raised.value.workdir is not None and not raised.value.workdir.exists()
    assert [p.name for p in workdirs.iterdir()] == ["outside"]
    assert asyncio.run(_db(db_url, "SELECT 1 FROM code_graphs")) == []


def test_unpacked_size_is_capped(tmp_path: Path) -> None:
    archive = tmp_path / "a.tar.gz"
    archive.write_bytes(pack("head", HEAD))
    (tmp_path / "src").mkdir()
    with pytest.raises(CodeGraphError, match="unpacks to more than"):
        extract(archive, tmp_path / "src", 100)


def test_archive_over_the_limit_fails_without_retry(db_url: str, settings, workdirs) -> None:  # noqa: F811
    archives = FakeArchives()
    with pytest.raises(CodeGraphError, match="ARCHIVE_MAX_BYTES"):
        asyncio.run(_build(db_url, settings, archives, max_bytes=100))
    assert archives.downloads == [HEAD]
    [event] = _events(db_url, "gitlab.call")
    assert "exceeds ARCHIVE_MAX_BYTES=100" in event["outcome"]
    assert asyncio.run(_db(db_url, "SELECT 1 FROM code_graphs")) == []
    assert list(workdirs.iterdir()) == []


def test_grode_timeout_kills_the_child_and_stores_nothing(db_url: str, settings, workdirs) -> None:  # noqa: F811
    started = time.monotonic()
    with pytest.raises(CodeGraphError, match="timeout"):
        asyncio.run(_build(db_url, settings, FakeArchives(), timeout=1,
                           target="tests.test_codegraph:sleepy_index"))
    assert time.monotonic() - started < 30  # killed, not waited for (the stub sleeps 60 s)
    [event] = _events(db_url, "grode.index")
    assert event["outcome"].startswith("timeout")
    assert asyncio.run(_db(db_url, "SELECT 1 FROM code_graphs")) == []
    assert list(workdirs.iterdir()) == []


def test_delete_graphs_older_than(db_url: str, settings) -> None:  # noqa: F811
    asyncio.run(_build(db_url, settings, FakeArchives()))

    async def scenario() -> int:
        conn = await asyncpg.connect(db_url)
        try:
            await conn.execute(
                "INSERT INTO code_graphs (project_id, sha, grode_version, graph, created_at)"
                " VALUES ($1, 'old', 'v', '\\x00', now() - interval '8 days')", PROJECT)
            return await delete_graphs_older_than(conn, 7)
        finally:
            await conn.close()

    assert asyncio.run(scenario()) == 1
    rows = asyncio.run(_db(db_url, "SELECT sha FROM code_graphs"))
    assert [r["sha"] for r in rows] == [HEAD]


def test_grode_version_is_the_locked_commit_and_schema() -> None:
    from grode.model import GRAPH_SCHEMA_VERSION

    locked = re.search(r'github\.com/dimoynwa/Grode\?branch=main#([0-9a-f]{40})',
                       (ROOT / "uv.lock").read_text())
    assert locked, "grode is not locked to a commit in uv.lock"
    assert grode_version() == f"{locked.group(1)[:12]}+schema{GRAPH_SCHEMA_VERSION}"
