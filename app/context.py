"""Review context of an MR from the Grode graphs of its head and base (FR-17, FR-33, FR-34).

:func:`map_diff` turns the per-file diffs into touched lines (new side ``+``,
old side ``-``) and classifies the methods whose spans hold them: *added*
(touched in head, absent from base), *modified* (in both) or *deleted*
(touched in base, gone from head). Members Grode synthesises (Lombok
accessors, record accessors, implicit constructors) are skipped: the graph
gives them their class's span, which is how they are recognised.

:class:`GrodeRetriever` is the :class:`~app.review_context.ContextRetriever`
that builds, per changed method: its source sliced by span, up to
``CONTEXT_MAX_CALLERS`` direct callers with their source, the endpoints that
reach it, the I/O it reaches, the tests that cover it and, for a deleted
method, the base callers that survive into head. Small changed files Grode
does not index (YAML, properties, Gradle, SQL) are read from the head
snapshot. The result is capped at ``MAX_CONTEXT_TOKENS``. If a graph cannot
be built or queried the context is diff-only, with a note saying so.

Manual check (needs ``docker compose up -d db`` and a reachable GitLab)::

    uv run python -m app.context <project> <iid> [--json context.json]
    MAX_CONTEXT_TOKENS=500 uv run python -m app.context <project> <iid>
    uv run python -m app.events tail
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg

from app.codegraph import CodeGraph, code_graph
from app.config import Settings
from app.events import record_event
from app.gitlab import GitLab
from app.review_context import ContextItem, ReviewContext, estimate_tokens

SOURCE = "grode"
UNAVAILABLE = "graph context unavailable"
_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
# A Grode role tag that explains why a method nobody calls still runs.
_ROLES = ("controller", "scheduled", "bean", "middleware", "aspect")


def touched_lines(diff: str) -> tuple[set[int], set[int]]:
    """``(touched new-side lines, removed old-side lines)`` of one file's unified diff.

    Touched new-side lines are the added ones and the position of each deletion.
    """
    added: set[int] = set()
    removed: set[int] = set()
    old = new = 0
    for line in diff.splitlines():
        if hunk := _HUNK.match(line):
            old, new = int(hunk[1]), int(hunk[2])
        elif line.startswith("+") and not line.startswith("+++"):
            added.add(new)
            new += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed.add(old)
            added.add(new)  # the position of the deletion in the new side
            old += 1
        elif not line.startswith("\\"):  # "\ No newline at end of file"
            old += 1
            new += 1
    return added, removed


@dataclass(frozen=True)
class ChangedMethod:
    kind: str  # added | modified | deleted
    id: str
    path: str
    start_line: int
    end_line: int


def _methods(graph: Any) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    """Written methods per file path; synthetic ones (their class's span) left out."""
    owner = {to: frm for (kind, frm, to) in graph.edges if kind == "HAS_METHOD"}
    by_path: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for node_id, attrs in graph.nodes.items():
        if attrs.get("kind") != "Method" or not attrs.get("path"):
            continue
        cls = graph.nodes.get(owner.get(node_id, ""), {})
        span = (attrs.get("start_line"), attrs.get("end_line"))
        # ponytail: a one-line class whose method shares its span is skipped too.
        if span == (cls.get("start_line"), cls.get("end_line")):
            continue
        by_path.setdefault(attrs["path"], []).append((node_id, attrs))
    return by_path


def map_diff(diffs: list[dict[str, Any]], head: Any, base: Any) -> tuple[list[ChangedMethod], list[str]]:
    """The changed methods of ``diffs``, and the changed head paths no method maps to."""
    head_methods, base_methods = _methods(head), _methods(base)
    # Grode reads YAML too (config keys), so "indexed" means "holds a method".
    indexed = {a.get("path") for g in (head, base) for a in g.nodes.values() if a.get("kind") == "Method"}
    changed: dict[str, ChangedMethod] = {}
    unmapped: list[str] = []
    for diff in diffs:
        added, removed = touched_lines(diff.get("diff", ""))
        new_path, old_path = diff["new_path"], diff["old_path"]
        if new_path not in indexed and old_path not in indexed:
            if not diff.get("deleted_file"):
                unmapped.append(new_path)
            continue
        for node_id, a in head_methods.get(new_path, []):
            if any(a["start_line"] <= n <= a["end_line"] for n in added):
                kind = "modified" if node_id in base.nodes else "added"
                changed[node_id] = ChangedMethod(kind, node_id, new_path, a["start_line"], a["end_line"])
        for node_id, a in base_methods.get(old_path, []):
            if node_id in changed or not any(a["start_line"] <= n <= a["end_line"] for n in removed):
                continue
            if node_id in head.nodes:
                h = head.nodes[node_id]
                changed[node_id] = ChangedMethod("modified", node_id, h["path"], h["start_line"], h["end_line"])
            else:
                changed[node_id] = ChangedMethod("deleted", node_id, old_path, a["start_line"], a["end_line"])
    return list(changed.values()), unmapped


def _called(text: str) -> str:
    """The name the outermost call of a call site's text invokes:
    ``lookup.service().count("c1")`` -> ``count``."""
    depth = 0
    for i in range(len(text) - 1, -1, -1):
        depth += {")": 1, "(": -1}.get(text[i], 0)
        if depth == 0 and text[i] == "(":
            return re.split(r"[^\w$<>]", text[:i])[-1]
    return ""


def _slice(graph: CodeGraph, attrs: dict[str, Any]) -> str:
    text = graph.source(attrs["path"]) or ""
    return "\n".join(text.splitlines()[attrs["start_line"] - 1:attrs["end_line"]])


def _short(node_id: str) -> str:
    """``com.acme.Foo#bar(String)`` -> ``Foo#bar(String)``."""
    cls, _, member = node_id.partition("#")
    return f"{cls.rsplit('.', 1)[-1]}#{member}" if member else node_id


def cap_whole(context: ReviewContext, max_tokens: int) -> ReviewContext:
    """``context.cap()`` with a budget shrunk until the whole rendering, omitted
    titles included, is under ``max_tokens`` (AC-34)."""
    budget = max_tokens
    while True:
        capped = context.cap(budget)
        over = estimate_tokens(capped.render()) - max_tokens
        if over <= 0 or not capped.items:
            return capped
        budget -= over


class _Queries:
    """One loaded graph and the Grode queries run on it, for one grode.query event."""

    def __init__(self, graph: CodeGraph, path: Path) -> None:
        import grode

        path.write_bytes(graph.data)
        self.code = graph
        self.g = grode.load(path)
        self.count = 0
        self.started = time.monotonic()

    def reached(self, method_id: str, arrow: str, target: str) -> list[Any]:
        """Rows of ``method_id <arrow> target`` other than the method itself, each once."""
        self.count += 1
        seen: dict[str, Any] = {}
        for row in self.g.query(f"{method_id} {arrow} {target}"):
            if row.step is not None and row.id != method_id:
                seen.setdefault(row.id, row)
        return list(seen.values())


class GrodeRetriever:
    """The Grode :class:`~app.review_context.ContextRetriever` (FR-17, FR-34)."""

    def __init__(self, gitlab: GitLab, conn: asyncpg.Connection, settings: Settings,
                 review_id: int | None = None) -> None:
        self.gitlab, self.conn, self.settings, self.review_id = gitlab, conn, settings, review_id
        self.graphs: dict[str, CodeGraph] = {}  # by side, for the CLI's cache report

    async def retrieve(self, project_id: int, diff_refs: dict[str, str],
                       diffs: list[dict[str, Any]]) -> ReviewContext:
        try:
            items = await self._items(project_id, diff_refs, diffs)
        except Exception as exc:  # any build or query failure: diff-only (FR-17)
            reason = f"{type(exc).__name__}: {exc}"
            items = [ContextItem("note", UNAVAILABLE, f"{UNAVAILABLE}; review the diff alone ({reason})")]
        return cap_whole(ReviewContext(items, source=SOURCE), self.settings.max_context_tokens)

    async def _graph(self, project_id: int, sha: str) -> CodeGraph:
        return await code_graph(self.gitlab, self.conn, project_id, sha,
                                timeout=self.settings.grode_timeout_seconds,
                                max_bytes=self.settings.archive_max_bytes, review_id=self.review_id)

    async def _items(self, project_id: int, diff_refs: dict[str, str],
                     diffs: list[dict[str, Any]]) -> list[ContextItem]:
        head_sha, base_sha = diff_refs["head_sha"], diff_refs["base_sha"]
        self.graphs["head"] = await self._graph(project_id, head_sha)
        self.graphs["base"] = await self._graph(project_id, base_sha)
        with tempfile.TemporaryDirectory(prefix="context-") as tmp:
            head = _Queries(self.graphs["head"], Path(tmp) / "head.jsonl")
            base = _Queries(self.graphs["base"], Path(tmp) / "base.jsonl")
            changed, unmapped = map_diff(diffs, head.g, base.g)
            in_diff = {c.id for c in changed}
            items = [self._method_item(m, in_diff, head, base) for m in changed]
            for side, sha in (("head", head_sha), ("base", base_sha)):
                q = head if side == "head" else base
                await record_event(
                    self.conn, project=str(project_id), type="grode.query", review_id=self.review_id,
                    agent="grode", latency_ms=round((time.monotonic() - q.started) * 1000), outcome="ok",
                    detail={"sha": sha, "side": side, "queries": q.count, "methods": len(changed)})
        for path in unmapped:
            text = self.graphs["head"].source(path)
            if text is not None and len(text.encode()) <= self.settings.context_file_max_bytes:
                items.append(ContextItem("file", f"file {path}", text))
        return items

    def _method_item(self, m: ChangedMethod, in_diff: set[str],
                     head: _Queries, base: _Queries) -> ContextItem:
        """One item per changed method, so the cap keeps or drops a method whole."""
        side = base if m.kind == "deleted" else head
        limit = self.settings.context_max_callers
        notes: list[str] = []
        sections = [(f"source {m.path}:{m.start_line}-{m.end_line}", _slice(side.code, side.g.nodes[m.id]))]

        def callers_section(title: str, rows: list[Any]) -> None:
            for r in rows[:limit]:
                a = head.g.nodes[r.id]
                sections.append((f"{title} {_short(r.id)} {a['path']}:{a['start_line']}", _slice(head.code, a)))

        # Methods only: an endpoint reaching it (HANDLED_BY) is listed as an endpoint, not a caller.
        callers = [r for r in side.reached(m.id, "<-1", "kind:Method") if not side.g.nodes[r.id].get("test")]
        if m.kind == "deleted":
            surviving = [r for r in callers if r.id in head.g.nodes]
            notes.append(f"{len(surviving)} base caller(s) survive into head and still call it"
                         if surviving else "no base caller survives into head")
            callers_section("surviving caller", surviving)
        else:
            endpoints = [r for r in side.reached(m.id, "<-", "kind:Endpoint") if r.kind == "Endpoint"]
            if not callers and not endpoints:
                notes.append(self._no_callers(m.id, head))
            if self._unresolved_may_reach(m.id, head):
                notes.append("callers may be incomplete: Grode could not resolve some call sites")
            repeated = [_short(r.id) for r in callers if r.id in in_diff]
            if repeated:
                notes.append("callers changed in this MR, shown on their own: " + ", ".join(repeated))
            callers_section("caller", [r for r in callers if r.id not in in_diff])
            if endpoints:
                sections.append(("endpoints reaching it", "\n".join(r.handle for r in endpoints)))
            io = [(r.id, r.handle) for r in side.reached(m.id, "->", "tag:io")]
            io = [(m.id, _short(m.id)), *io]  # Grode tags the method doing the I/O itself too
            io = [f"{handle} [{', '.join(t for t in tags if t != 'io')}]" for node_id, handle in io
                  if "io" in (tags := side.g.nodes[node_id].get("tags", ()))]
            if io:
                sections.append(("I/O it reaches", "\n".join(io)))
            tests = [r for r in side.reached(m.id, "<-", "tag:test") if side.g.nodes[r.id].get("test")]
            if tests:
                sections.append(("covering tests", "\n".join(r.handle for r in tests)))

        text = "\n".join([*(f"note: {n}" for n in notes),
                          *(f"--- {title}\n{body}" for title, body in sections)])
        return ContextItem("method", f"{m.kind} {m.id} ({m.path}:{m.start_line}-{m.end_line})", text)

    @staticmethod
    def _no_callers(method_id: str, head: _Queries) -> str:
        owner = method_id.partition("#")[0]
        tags = [*head.g.nodes[method_id].get("tags", ()), *head.g.nodes.get(owner, {}).get("tags", ())]
        roles = [t for t in tags if any(r in t.split(".") for r in _ROLES)]
        wording = "no static callers; may be framework-invoked"
        return f"{wording} ({', '.join(dict.fromkeys(roles))})" if roles else wording

    @staticmethod
    def _unresolved_may_reach(method_id: str, head: _Queries) -> bool:
        """The method has unresolved call sites, or one elsewhere calls a method of
        its name (library calls, which Grode knows are outside the project, aside)."""
        name = method_id.partition("#")[2].partition("(")[0]
        for node_id, attrs in head.g.nodes.items():
            for site in attrs.get("unresolved") or ():
                if site.get("reason") == "library_type":
                    continue
                if node_id == method_id or _called(site.get("text") or "") == name:
                    return True
        return False


def summary(context: ReviewContext, max_tokens: int) -> str:
    """The CLI's report: changed methods, their related items, the token estimate."""
    lines = [f"{item.kind:9} {item.title}" for item in context.items]
    lines += [f"omitted   {title}" for title in context.omitted]
    used = estimate_tokens(context.render())
    lines.append(f"context ~{used} tokens (cap {max_tokens}), capped={str(context.capped).lower()}")
    return "\n".join(lines)


async def _run(args: argparse.Namespace) -> int:
    from app.config import load_settings
    from app.db import apply_schema, connect

    settings = load_settings()
    conn = await connect(settings)
    try:
        await apply_schema(conn, settings.embedding_dimensions)
        async with GitLab(settings, conn) as gitlab:
            mr = await gitlab.merge_request(args.project, args.iid)
            diffs = await gitlab.diffs(args.project, args.iid)
            retriever = GrodeRetriever(gitlab, conn, settings)
            context = await retriever.retrieve(args.project, mr["diff_refs"], diffs)
    finally:
        await conn.close()
    for side, graph in retriever.graphs.items():
        print(f"{side} graph: {'cache hit, nothing downloaded' if graph.cache_hit else 'built'}")
    print(summary(context, settings.max_context_tokens))
    if args.json:
        Path(args.json).write_text(context.to_json())
        print(f"wrote {args.json}")
    if args.render:
        print(context.render())
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.context", description=__doc__.splitlines()[0])
    parser.add_argument("project", type=int, help="GitLab project id")
    parser.add_argument("iid", type=int, help="merge request iid")
    parser.add_argument("--json", help="write the context here, for the specialist CLIs' --context")
    parser.add_argument("--render", action="store_true", help="print the context as the specialists see it")
    return asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
