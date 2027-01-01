"""The publish job: an approved review onto its MR, without LLM calls (FR-13, FR-16, FR-32).

:func:`publish_review` re-reads the MR first: closed, merged or moved to a newer
head means ``superseded`` and nothing is posted. Otherwise each selected finding
(the approval's ``finding_ids``, or all) whose line range holds a changed line
becomes an inline discussion on the first such line, positioned with the MR's
``diff_refs``; the rest are listed in one summary note with counts per severity
and agent, which starts with "Changes requested" when a HIGH or CRITICAL finding
is published. The bot never approves, blocks or merges the MR.

Retry-safe: every body ends with a hidden marker (the finding's fingerprint, or
the review id for the summary), and the MR's notes are read before posting. A
fingerprint already on the MR, from an earlier attempt or an older head's
review, is not posted again; the summary is posted at most once per review and
its note id stored. GitLab calls retry inside :class:`~app.gitlab.GitLab`; a
failure that remains makes the review ``publish_failed`` with an ``error`` event.
With ``PUBLISH_ENABLED=false`` nothing is posted and the review is ``publish_failed``.

Manual check (worker running, a pending review; needs GitLab)::

    curl -X POST -H "Authorization: Bearer $MY_TOKEN" localhost:8000/reviews/1/approve
    uv run python -m app.reviews show 1        # state=published, findings published_at
    uv run python -m app.events tail           # gitlab.call POST .../discussions, .../notes
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from typing import Any

import asyncpg

from app.config import Settings
from app.events import record_event
from app.gitlab import GitLab

SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_MARKER = re.compile(r"<!-- ai-pr-review:(\S+) -->")


def changed_lines(diffs: list[dict[str, Any]]) -> dict[str, dict[int, str]]:
    """``{new_path: {new line number: added line text}}`` from GitLab's per-file diffs."""
    changed: dict[str, dict[int, str]] = {}
    for d in diffs:
        if d.get("deleted_file"):
            continue
        lines, line = changed.setdefault(d["new_path"], {}), 0
        for text in d.get("diff", "").splitlines():
            if hunk := _HUNK.match(text):
                line = int(hunk[1])
            elif text.startswith("+"):
                lines[line] = text[1:]
                line += 1
            elif text.startswith(" "):
                line += 1
    return changed


def fingerprint(file_path: str, category: str, line_text: str) -> str:
    """FR-13: ``(file_path, category, normalized anchored line)``, hashed."""
    normalized = " ".join(line_text.split())
    return hashlib.sha256(f"{file_path}\0{category}\0{normalized}".encode()).hexdigest()[:32]


def marker(key: str) -> str:
    return f"\n\n<!-- ai-pr-review:{key} -->"


def finding_body(f: asyncpg.Record) -> str:
    text = f"**{f['severity']}** · {f['category']} · {f['agent_type']}\n\n{f['summary']}"
    if f["suggestion"]:
        text += f"\n\nSuggestion: {f['suggestion']}"
    return text


def summary_body(review_id: int, published: list[asyncpg.Record], unchanged: list[asyncpg.Record]) -> str:
    severities = Counter(f["severity"] for f in published)
    agents = Counter(f["agent_type"] for f in published)
    lines = ["**Changes requested**\n"] if severities["CRITICAL"] or severities["HIGH"] else []
    lines.append(f"AI review: {len(published)} finding(s).")
    if published:
        lines.append("By severity: " + ", ".join(f"{s} {severities[s]}" for s in SEVERITIES if severities[s]))
        lines.append("By agent: " + ", ".join(f"{a} {n}" for a, n in sorted(agents.items())))
    if unchanged:
        lines.append("\nOn lines this MR does not change:")
        lines += [f"- `{f['file_path']}:{f['line_start']}` **{f['severity']}** {f['category']}: {f['summary']}"
                  for f in unchanged]
    return "\n".join(lines) + marker(f"summary-{review_id}")


async def fail(pool: asyncpg.Pool, review: asyncpg.Record, error: str) -> str:
    await pool.execute("UPDATE reviews SET state = 'publish_failed', error = $2, updated_at = now()"
                       " WHERE id = $1 AND state = 'approved'", review["id"], error)
    await record_event(pool, project=review["project_path"], type="error", review_id=review["id"],
                       agent="publish", outcome=error)
    return "publish_failed"


async def publish_review(pool: asyncpg.Pool, gitlab: GitLab, settings: Settings, review_id: int) -> str:
    """Publish an ``approved`` review; return its state afterwards."""
    review = await pool.fetchrow("SELECT * FROM reviews WHERE id = $1", review_id)
    if review is None or review["state"] != "approved":
        return review["state"] if review else "missing"  # closed, superseded ... meanwhile
    if not settings.publish_enabled:
        return await fail(pool, review, "publishing is disabled (PUBLISH_ENABLED=false)")
    project, iid = review["project_id"], review["mr_iid"]
    try:
        mr = await gitlab.merge_request(project, iid, review_id)
        if mr["state"] != "opened" or mr["diff_refs"]["head_sha"] != review["head_sha"]:
            await pool.execute("UPDATE reviews SET state = 'superseded', updated_at = now()"
                               " WHERE id = $1 AND state = 'approved'", review_id)
            return "superseded"
        changed = changed_lines(await gitlab.diffs(project, iid, review_id))
        # marker -> id of the note that carries it
        on_mr = {m: n["id"] for n in await gitlab.notes(project, iid, review_id)
                 for m in _MARKER.findall(n.get("body") or "")}
        chosen = await pool.fetchval("SELECT finding_ids FROM hitl_decisions WHERE review_id = $1"
                                     " AND decision = 'approve' ORDER BY id DESC LIMIT 1", review_id)
        findings = await pool.fetch("SELECT * FROM findings WHERE review_id = $1"
                                    " AND ($2::bigint[] IS NULL OR id = ANY($2)) ORDER BY id", review_id, chosen)
        unchanged = []
        for f in findings:
            lines = changed.get(f["file_path"], {})
            anchor = next((n for n in range(f["line_start"], f["line_end"] + 1) if n in lines), None)
            if anchor is None:
                unchanged.append(f)
                continue
            fp = fingerprint(f["file_path"], f["category"], lines[anchor])
            if fp not in on_mr:
                await gitlab.create_discussion(project, iid, finding_body(f) + marker(fp), diff_refs=mr["diff_refs"],
                                               new_path=f["file_path"], new_line=anchor, review_id=review_id)
                on_mr[fp] = None
            await pool.execute("UPDATE findings SET fingerprint = $2, published_at = coalesce(published_at, now())"
                               " WHERE id = $1", f["id"], fp)
        note_id = on_mr.get(f"summary-{review_id}")  # posted by an attempt that failed afterwards
        if note_id is None:
            note_id = (await gitlab.create_note(project, iid, summary_body(review_id, list(findings), unchanged),
                                                review_id=review_id))["id"]
        await pool.execute("UPDATE reviews SET summary_note_id = $2 WHERE id = $1", review_id, note_id)
    except Exception as exc:  # GitLab still failing after its retries, or a bad payload
        return await fail(pool, review, f"{type(exc).__name__}: {exc}")
    await pool.execute("UPDATE reviews SET state = 'published', error = NULL, updated_at = now()"
                       " WHERE id = $1 AND state = 'approved'", review_id)
    return "published"
