"""GitLab REST v4 client with a Personal Access Token (FR-7, FR-20, NFR-6).

Every HTTP attempt has a timeout and is appended to ``agent_events`` as a
``gitlab.call`` event with its latency. Transport errors, 429 and 5xx are
retried up to 3 times with exponential backoff; other 4xx fail at once.

Manual check::

    docker compose up -d db redis
    uv run python -m app.gitlab mr <project> <iid>
    uv run python -m app.gitlab access <project> <username>
    uv run python -m app.events tail

``mr`` prints title, state, draft, diff_refs and the changed files with added
and removed line counts; ``access`` prints the user's access level, e.g.
``Maintainer (40)``; ``tail`` shows one ``gitlab.call`` event per request.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

import asyncpg
import httpx

from app.config import ConfigError, Settings, load_settings
from app.db import apply_schema, connect
from app.events import record_event

ACCESS_LEVELS = {
    0: "No access",
    5: "Minimal access",
    10: "Guest",
    15: "Planner",
    20: "Reporter",
    30: "Developer",
    40: "Maintainer",
    50: "Owner",
}


class GitLabError(RuntimeError):
    """A GitLab call failed for good; ``status`` is the HTTP status, if any."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _project(project: str | int) -> str:
    return quote(str(project), safe="")


def _retryable(status: int) -> bool:
    return status == 429 or status >= 500


class GitLab:
    """Async GitLab client; use as ``async with GitLab(settings, conn) as gitlab``."""

    def __init__(
        self,
        settings: Settings,
        conn: asyncpg.Connection,
        *,
        timeout: float = 30,
        retries: int = 3,
        backoff: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.conn = conn
        self.retries = retries
        self.backoff = backoff
        self.http = httpx.AsyncClient(
            base_url=f"{settings.gitlab_url}/api/v4",
            headers={"PRIVATE-TOKEN": settings.gitlab_token.get_secret_value()},
            timeout=timeout,
            transport=transport,
        )

    async def __aenter__(self) -> "GitLab":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.http.aclose()

    async def _call(
        self,
        method: str,
        path: str,
        *,
        project: str | int,
        review_id: int | None = None,
        params: dict[str, Any] | None = None,
        json: Any = None,
        sink: Callable[[httpx.Response], Awaitable[None]] | None = None,
    ) -> httpx.Response:
        """One request with retries; ``sink`` consumes a successful body as it streams.

        Without ``sink`` the body is read whole. A transport error while the
        sink is reading is retried like any other, so the sink must start over
        on each call. A :class:`GitLabError` the sink raises is final.
        """
        for attempt in range(self.retries + 1):
            started = time.monotonic()
            failure: GitLabError | None = None
            try:
                async with self.http.stream(method, path, params=params, json=json) as response:
                    status: int | None = response.status_code
                    if response.is_success and sink is not None:
                        await sink(response)
                    else:
                        await response.aread()
                outcome = "ok" if response.is_success else f"error: HTTP {status}"
            except httpx.TransportError as exc:
                response, status = None, None
                outcome = f"error: {type(exc).__name__}: {exc}"
            except GitLabError as exc:
                failure, outcome = exc, f"error: {exc}"
            await record_event(
                self.conn,
                project=str(project),
                type="gitlab.call",
                review_id=review_id,
                agent="gitlab",
                latency_ms=round((time.monotonic() - started) * 1000),
                outcome=f"{method} {path} {outcome}",
            )
            if failure is not None:
                raise failure
            if response is not None and response.is_success:
                return response
            if status is not None and not _retryable(status):
                break
            if attempt < self.retries:
                await asyncio.sleep(self.backoff * 2**attempt)
        raise GitLabError(f"{method} {path} failed: {outcome}", status)

    async def _get(self, path: str, project: str | int, **kwargs: Any) -> Any:
        return (await self._call("GET", path, project=project, **kwargs)).json()

    async def _get_all(
        self, path: str, project: str | int, review_id: int | None = None
    ) -> list[Any]:
        """Every page of a list endpoint, following ``X-Next-Page``."""
        items: list[Any] = []
        page = "1"
        while page:
            response = await self._call(
                "GET", path, project=project, review_id=review_id,
                params={"per_page": 100, "page": page},
            )
            items.extend(response.json())
            page = response.headers.get("x-next-page", "")
        return items

    def _mr_path(self, project: str | int, iid: int) -> str:
        return f"/projects/{_project(project)}/merge_requests/{iid}"

    async def merge_request(
        self, project: str | int, iid: int, review_id: int | None = None
    ) -> dict[str, Any]:
        """The MR, including ``title``, ``state``, ``draft`` and ``diff_refs``."""
        return await self._get(self._mr_path(project, iid), project, review_id=review_id)

    async def diffs(
        self, project: str | int, iid: int, review_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Per-file diffs (``old_path``, ``new_path``, ``diff``, ``new_file`` ...)."""
        return await self._get_all(f"{self._mr_path(project, iid)}/diffs", project, review_id)

    async def compare(self, project: str | int, base_sha: str, head_sha: str) -> list[dict[str, Any]]:
        """Per-file diffs between two commits, as ``diffs`` returns them; with the
        MR's ``diff_refs`` this is the MR diff at that head (GitLab may truncate it)."""
        data = await self._get(f"/projects/{_project(project)}/repository/compare", project,
                               params={"from": base_sha, "to": head_sha, "straight": "true"})
        return data["diffs"]

    async def notes(
        self, project: str | int, iid: int, review_id: int | None = None
    ) -> list[dict[str, Any]]:
        return await self._get_all(f"{self._mr_path(project, iid)}/notes", project, review_id)

    async def discussions(
        self, project: str | int, iid: int, review_id: int | None = None
    ) -> list[dict[str, Any]]:
        return await self._get_all(
            f"{self._mr_path(project, iid)}/discussions", project, review_id
        )

    async def create_note(
        self, project: str | int, iid: int, body: str, review_id: int | None = None
    ) -> dict[str, Any]:
        response = await self._call(
            "POST", f"{self._mr_path(project, iid)}/notes",
            project=project, review_id=review_id, json={"body": body},
        )
        return response.json()

    async def create_discussion(
        self,
        project: str | int,
        iid: int,
        body: str,
        *,
        diff_refs: dict[str, str],
        new_path: str,
        new_line: int | None = None,
        old_path: str | None = None,
        old_line: int | None = None,
        review_id: int | None = None,
    ) -> dict[str, Any]:
        """Inline discussion on a diff line, positioned with the MR's ``diff_refs``."""
        position: dict[str, Any] = {
            "position_type": "text",
            "base_sha": diff_refs["base_sha"],
            "start_sha": diff_refs["start_sha"],
            "head_sha": diff_refs["head_sha"],
            "new_path": new_path,
            "old_path": old_path or new_path,
        }
        if new_line is not None:
            position["new_line"] = new_line
        if old_line is not None:
            position["old_line"] = old_line
        response = await self._call(
            "POST", f"{self._mr_path(project, iid)}/discussions",
            project=project, review_id=review_id,
            json={"body": body, "position": position},
        )
        return response.json()

    async def archive(
        self, project: str | int, sha: str, dest: Path, *, max_bytes: int,
        review_id: int | None = None,
    ) -> int:
        """Stream ``repository/archive.tar.gz`` of ``sha`` into ``dest``; return its size.

        A body over ``max_bytes`` (``ARCHIVE_MAX_BYTES``) fails at once, not retried.
        """

        async def write(response: httpx.Response) -> None:
            size = 0
            with dest.open("wb") as out:  # "wb": a retried download starts over
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise GitLabError(f"archive of {sha} exceeds ARCHIVE_MAX_BYTES={max_bytes}")
                    out.write(chunk)

        await self._call("GET", f"/projects/{_project(project)}/repository/archive.tar.gz",
                         project=project, review_id=review_id, params={"sha": sha}, sink=write)
        return dest.stat().st_size

    async def current_user(self) -> dict[str, Any]:
        return await self._get("/user", "gitlab")

    async def access_level(self, project: str | int, username: str) -> int:
        """Effective access level (inherited included); 0 if not a member."""
        users = await self._get("/users", project, params={"username": username})
        if not users:
            return 0
        try:
            member = await self._get(
                f"/projects/{_project(project)}/members/all/{users[0]['id']}", project
            )
        except GitLabError as exc:
            if exc.status == 404:
                return 0
            raise
        return int(member["access_level"])


def line_counts(diff: str) -> tuple[int, int]:
    """Added and removed lines of one file's unified diff."""
    lines = diff.splitlines()
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    return added, removed


def format_mr(mr: dict[str, Any], diffs: list[dict[str, Any]]) -> str:
    refs = mr.get("diff_refs") or {}
    lines = [
        f"title:     {mr['title']}",
        f"state:     {mr['state']}",
        f"draft:     {str(mr.get('draft', False)).lower()}",
        f"base_sha:  {refs.get('base_sha')}",
        f"start_sha: {refs.get('start_sha')}",
        f"head_sha:  {refs.get('head_sha')}",
        f"files:     {len(diffs)}",
    ]
    total_added = total_removed = 0
    for diff in diffs:
        added, removed = line_counts(diff.get("diff", ""))
        total_added += added
        total_removed += removed
        path = diff["new_path"]
        if diff.get("renamed_file"):
            path = f"{diff['old_path']} -> {path}"
        lines.append(f"  +{added:<5} -{removed:<5} {path}")
    lines.append(f"total:     +{total_added} -{total_removed}")
    return "\n".join(lines)


async def _run(args: argparse.Namespace, settings: Settings) -> None:
    conn = await connect(settings)
    try:
        await apply_schema(conn, settings.embedding_dimensions)
        async with GitLab(settings, conn) as gitlab:
            if args.command == "mr":
                mr = await gitlab.merge_request(args.project, args.iid)
                diffs = await gitlab.diffs(args.project, args.iid)
                print(format_mr(mr, diffs))
            else:
                level = await gitlab.access_level(args.project, args.username)
                print(f"{ACCESS_LEVELS.get(level, 'Unknown')} ({level})")
    finally:
        await conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.gitlab", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    mr = commands.add_parser("mr", help="print an MR with its diff_refs and changed files")
    mr.add_argument("project", help="project path or numeric ID")
    mr.add_argument("iid", type=int)
    access = commands.add_parser("access", help="print a user's access level on a project")
    access.add_argument("project", help="project path or numeric ID")
    access.add_argument("username")
    args = parser.parse_args(argv)
    try:
        asyncio.run(_run(args, load_settings()))
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    except GitLabError as exc:
        print(f"gitlab error: {exc}", file=sys.stderr)
        return 1
    except (OSError, asyncpg.PostgresError) as exc:
        print(f"database error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
