"""The Grode code graph of one commit, built on demand and cached (FR-18, FR-35, FR-36, FR-37).

:func:`code_graph` returns the graph of ``(project_id, sha)``. On a cache hit
(a ``code_graphs`` row built by the installed Grode version) it downloads and
builds nothing. Otherwise it:

1. streams the GitLab archive of ``sha`` (``GitLab.archive``, ``ARCHIVE_MAX_BYTES``);
2. extracts it into a fresh temporary directory with ``tarfile``'s ``data``
   filter: absolute paths, ``..`` and links leading outside are refused, and
   nothing from the archive is ever executed (FR-37);
3. runs ``grode.index(root, out, include_tests=True, workers=1)`` in a spawned
   child process, killed after ``GRODE_TIMEOUT_SECONDS``;
4. stores the JSON-lines graph gzip-compressed in ``code_graphs`` with
   :func:`grode_version`, and records a ``grode.index`` event.

The archive is stored with the graph: it is the commit's snapshot, from which
:meth:`CodeGraph.source` reads a file's text in memory (FR-34 slices method
source by span from the same snapshot), on a cache hit too.

The temporary directory is removed whatever happens. Any failure raises
:class:`CodeGraphError`; the review then falls back to diff-only context (T-35).

Manual check (needs ``docker compose up -d db`` and a reachable GitLab)::

    uv run python -m app.codegraph build <project> <sha>     # build, then 'cache hit'
    GRODE_TIMEOUT_SECONDS=1 uv run python -m app.codegraph build <project> <other sha>
    uv run python -m app.codegraph version
    uv run python -m app.events tail
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import importlib
import importlib.metadata
import io
import json
import multiprocessing
import shutil
import sys
import tarfile
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

import asyncpg

from app.events import record_event
from app.gitlab import GitLab, GitLabError

GRODE_INDEX = "grode:index"
# The archive limit is on the download; unpacked text compresses ~5-10x, so
# allow this much more on disk before calling it an archive bomb.
UNPACKED_FACTOR = 20


class CodeGraphError(RuntimeError):
    """The graph could not be built: download, extraction, Grode error or timeout.

    ``workdir`` is the (already removed) temporary directory of the attempt.
    """

    workdir: Path | None = None


@dataclass
class CodeGraph:
    """A commit's graph and snapshot.

    ``data`` is Grode's JSON-lines graph, uncompressed; ``archive`` is the
    commit's GitLab archive (tar.gz), read through :meth:`source`.
    """

    data: bytes
    archive: bytes
    version: str
    cache_hit: bool
    stats: dict[str, Any] = field(default_factory=dict)

    def source(self, path: str) -> str | None:
        """Text of the regular file ``path`` (relative to the project root, as in
        the graph's ``path``), or ``None`` when the snapshot has no such file.

        Read from the archive in memory: nothing is written to disk, and a link
        member is never followed.
        """
        tar, prefix = self._snapshot
        try:
            member = tar.getmember(prefix + path)
        except KeyError:
            return None
        handle = tar.extractfile(member) if member.isfile() else None
        return handle.read().decode("utf-8", "replace") if handle else None

    @cached_property
    def _snapshot(self) -> tuple[tarfile.TarFile, str]:
        # Decompressed once for random access. Only archives that passed
        # extract()'s unpacked-size cap are ever stored, so this is bounded.
        # ponytail: the whole tar sits in memory; index member offsets if that is too much.
        tar = tarfile.open(fileobj=io.BytesIO(gzip.decompress(self.archive)))
        tops = {name.split("/", 1)[0] for name in tar.getnames()}
        top = tops.pop() if len(tops) == 1 else None
        prefix = f"{top}/" if top and tar.getmember(top).isdir() else ""
        return tar, prefix


def grode_version() -> str:
    """The installed Grode: its locked git commit plus ``GRAPH_SCHEMA_VERSION``."""
    from grode.model import GRAPH_SCHEMA_VERSION

    direct = json.loads(importlib.metadata.distribution("grode").read_text("direct_url.json") or "{}")
    commit = direct.get("vcs_info", {}).get("commit_id") or importlib.metadata.version("grode")
    return f"{commit[:12]}+schema{GRAPH_SCHEMA_VERSION}"


def extract(archive: Path, dest: Path, max_bytes: int) -> Path:
    """Unpack ``archive`` into the empty directory ``dest``; return the project root.

    GitLab archives hold one top-level ``<project>-<sha>`` directory, which is
    the root. Raises :class:`CodeGraphError` on a hostile or oversized archive.
    """
    total = 0

    def guarded(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
        nonlocal total
        member = tarfile.data_filter(member, path)  # absolute, '..', outside links: refused
        total += member.size
        if total > max_bytes:
            raise CodeGraphError(f"archive unpacks to more than {max_bytes} bytes")
        return member

    try:
        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(dest, filter=guarded)
    except (tarfile.TarError, OSError) as exc:
        raise CodeGraphError(f"archive refused: {type(exc).__name__}: {exc}") from exc
    entries = list(dest.iterdir())
    return entries[0] if len(entries) == 1 and entries[0].is_dir() else dest


def _index_child(target: str, root: str, out: str, report: str) -> None:
    """Child process body: run the indexer and write its run report as JSON."""
    module, name = target.split(":")
    result = getattr(importlib.import_module(module), name)(
        Path(root), Path(out), include_tests=True, workers=1)
    Path(report).write_text(json.dumps(result, default=str))


async def run_index(root: Path, out: Path, timeout: float,
                    target: str = GRODE_INDEX) -> dict[str, Any]:
    """Index ``root`` into ``out`` in a spawned child; kill it after ``timeout`` seconds."""
    report = out.with_suffix(".report.json")
    child = multiprocessing.get_context("spawn").Process(
        target=_index_child, args=(target, str(root), str(out), str(report)), daemon=True)
    child.start()
    await asyncio.to_thread(child.join, timeout)
    if child.is_alive():
        child.kill()
        await asyncio.to_thread(child.join)
        raise CodeGraphError(f"timeout: Grode ran longer than {timeout:g}s and was killed")
    if child.exitcode != 0 or not report.is_file():
        raise CodeGraphError(f"error: Grode exited with code {child.exitcode}")
    return json.loads(report.read_text())


async def code_graph(gitlab: GitLab, conn: asyncpg.Connection, project_id: int, sha: str, *,
                     timeout: float, max_bytes: int, review_id: int | None = None,
                     target: str = GRODE_INDEX) -> CodeGraph:
    """The graph of ``sha``, from the cache or built now (see the module docstring)."""
    version = grode_version()
    # A row without its archive (stored before the snapshot was kept) is a miss.
    cached = await conn.fetchrow(
        "SELECT graph, archive FROM code_graphs WHERE project_id = $1 AND sha = $2"
        " AND grode_version = $3 AND archive IS NOT NULL", project_id, sha, version)
    if cached is not None:
        return CodeGraph(gzip.decompress(cached["graph"]), cached["archive"], version,
                         cache_hit=True)

    work = Path(tempfile.mkdtemp(prefix="codegraph-"))
    stats: dict[str, Any] = {"workdir": str(work)}
    try:
        archive = work / "archive.tar.gz"
        started = time.monotonic()
        try:
            stats["archive_bytes"] = await gitlab.archive(
                project_id, sha, archive, max_bytes=max_bytes, review_id=review_id)
        except GitLabError as exc:
            raise CodeGraphError(f"archive download failed: {exc}") from exc
        stats["download_seconds"] = round(time.monotonic() - started, 3)
        (work / "src").mkdir()
        root = extract(archive, work / "src", max_bytes * UNPACKED_FACTOR)
        snapshot = archive.read_bytes()
        archive.unlink()

        out = work / "graph.jsonl"
        started = time.monotonic()
        try:
            report = await run_index(root, out, timeout, target)
        except CodeGraphError as exc:
            await _index_event(conn, project_id, sha, version, review_id, started, str(exc), {})
            raise
        counts = report.get("graph counts", {})
        detail = {"nodes": counts.get("nodes"), "edges": sum(counts.get("edges", {}).values()),
                  "file_errors": len(report.get("file errors", []))}
        stats |= detail | {"index_seconds": round(time.monotonic() - started, 3)}
        await _index_event(conn, project_id, sha, version, review_id, started, "ok", detail)

        data = out.read_bytes()
        packed = gzip.compress(data)
        stats["stored_bytes"] = len(packed) + len(snapshot)
        # Concurrent builds of one key both land here; the last one wins, one row stays.
        await conn.execute(
            "INSERT INTO code_graphs (project_id, sha, grode_version, graph, archive)"
            " VALUES ($1, $2, $3, $4, $5)"
            " ON CONFLICT (project_id, sha) DO UPDATE SET grode_version = EXCLUDED.grode_version,"
            " graph = EXCLUDED.graph, archive = EXCLUDED.archive, created_at = now()",
            project_id, sha, version, packed, snapshot)
        return CodeGraph(data, snapshot, version, cache_hit=False, stats=stats)
    except CodeGraphError as exc:
        exc.workdir = work
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def _index_event(conn: asyncpg.Connection, project_id: int, sha: str, version: str,
                       review_id: int | None, started: float, outcome: str,
                       detail: dict[str, Any]) -> None:
    await record_event(conn, project=str(project_id), type="grode.index", review_id=review_id,
                       agent="grode", latency_ms=round((time.monotonic() - started) * 1000),
                       outcome=outcome, detail={"sha": sha, "grode_version": version, **detail})


async def delete_graphs_older_than(conn: asyncpg.Connection, days: int) -> int:
    """Delete cached graphs older than ``days`` (FR-27); return how many went."""
    status = await conn.execute(
        "DELETE FROM code_graphs WHERE created_at < now() - make_interval(days => $1)", days)
    return int(status.split()[-1])


async def _build(args: argparse.Namespace) -> int:
    from app.config import load_settings
    from app.db import apply_schema, connect

    settings = load_settings()
    conn = await connect(settings)
    try:
        await apply_schema(conn, settings.embedding_dimensions)
        async with GitLab(settings, conn) as gitlab:
            try:
                graph = await code_graph(gitlab, conn, args.project, args.sha,
                                         timeout=settings.grode_timeout_seconds,
                                         max_bytes=settings.archive_max_bytes)
            except CodeGraphError as exc:
                stored = await conn.fetchval(
                    "SELECT count(*) FROM code_graphs WHERE project_id = $1 AND sha = $2",
                    args.project, args.sha)
                print(f"failed: {exc}")
                print(f"stored rows for this commit: {stored}")
                if exc.workdir is not None:
                    gone = "removed" if not exc.workdir.exists() else "STILL PRESENT"
                    print(f"temporary directory {exc.workdir} {gone}")
                return 1
    finally:
        await conn.close()
    print(f"grode version {graph.version}")
    if graph.cache_hit:
        print(f"cache hit: graph {len(graph.data)} bytes, snapshot {len(graph.archive)} bytes,"
              " nothing downloaded or built")
        return 0
    s = graph.stats
    print(f"archive {s['archive_bytes']} bytes in {s['download_seconds']}s")
    print(f"indexed in {s['index_seconds']}s: {s['nodes']} nodes, {s['edges']} edges, "
          f"{s['file_errors']} file errors")
    print(f"stored {s['stored_bytes']} bytes: graph gzip ({len(graph.data)} raw)"
          f" + snapshot archive {len(graph.archive)}")
    gone = "removed" if not Path(s["workdir"]).exists() else "STILL PRESENT"
    print(f"temporary directory {s['workdir']} {gone}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.codegraph",
                                     description="Grode code graph of a commit (FR-18).")
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="build (or read from cache) the graph of a commit")
    build.add_argument("project", type=int, help="GitLab project id")
    build.add_argument("sha", help="commit SHA")
    sub.add_parser("version", help="the installed Grode version (cache key)")
    args = parser.parse_args(argv)
    if args.command == "version":
        print(grode_version())
        return 0
    return asyncio.run(_build(args))


if __name__ == "__main__":
    sys.exit(main())
